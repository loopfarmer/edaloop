"""The checks. Each reads the design, runs one authority, and reports evidence.

Which tool is the authority for which question is decided here and nowhere
else. See docs/AUTHORITY.md for why each choice was made.
"""
from __future__ import annotations

import collections
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from dataclasses import asdict
from pathlib import Path

import numpy as np
import skrf
import yaml

from . import parts_api, power, spice, thermal, toolchain
from .em_diagnose import diagnose
from .ledger import ERROR, FAIL, PASS, WARN, Evidence, Finding, sha_bytes, sha_file
from .pcbfile import Board, compare_copper
from .project import Project, ProjectError

REGISTRY = {}


def check(name, stage, needs_board=True, version=1, tools=()):
    """Register a check. Raise `version` whenever a change could turn an old result's verdict over, so that evidence the
    old logic wrote goes stale rather than standing for the new one. `tools` names the toolchain keys the check runs.
    """
    def deco(fn):
        REGISTRY[name] = dict(fn=fn, stage=stage, needs_board=needs_board, doc=(fn.__doc__ or "").strip(),
                              version=int(version), tools=tuple(tools))
        return fn
    return deco


# Inputs that aren't the design: which logic wrote the evidence, and which installed tools it ran. They start with "@",
# which no relative file path does.
CHECK_KEY = "@check"
TOOL_KEY = "@tool:"


def tool_identity(key: str) -> str:
    """The installed tool's resolved path, size and modification time. Reinstalling or upgrading it changes this.

    A stat, not a version probe, because the gate reads it on every status. It can't tell two builds apart that
    share all three, which a reinstall from a package manager doesn't do.
    """
    if key == "ocp":
        from importlib.metadata import PackageNotFoundError, version

        try:
            return version("cadquery-ocp-novtk")
        except PackageNotFoundError:
            return ABSENT
    where = str(toolchain.paths().get(key) or "")
    found = shutil.which(where) or where
    path = Path(found).expanduser() if found else None
    if not path or not path.exists():
        return ABSENT
    path = path.resolve()
    st = path.stat()
    return _digest([str(path), st.st_size, st.st_mtime_ns])


def check_identity(name: str) -> dict[str, str]:
    """The non-design inputs every result of `name` records: its logic version and each tool it runs."""
    spec = REGISTRY[name]
    return {CHECK_KEY: f"{name} v{spec['version']}", **{TOOL_KEY + t: tool_identity(t) for t in spec["tools"]}}


class Outcome:
    def __init__(self, inputs, metrics=None, findings=None, tools=None, artifacts=None, summary=""):
        self.inputs, self.metrics = inputs, metrics or {}
        self.findings, self.tools = findings or [], tools or {}
        self.artifacts, self.summary = artifacts or [], summary


# Recorded for an input that wasn't there when the check ran, so that creating it later makes the evidence stale.
ABSENT = "absent"


def _files(p: Project, *paths, _seen=None) -> dict[str, str]:
    out = {}
    seen = set() if _seen is None else _seen
    for path in paths:
        if not path:
            continue
        path = Path(path)
        if path.resolve() in seen:
            continue
        seen.add(path.resolve())
        key = str(path.relative_to(p.root))
        if not path.exists():
            out[key] = ABSENT
            continue
        out[key] = sha_file(path)
        # A change on a channel's page is a change to the schematic, though the root's bytes stay the same.
        if str(path).endswith(".kicad_sch"):
            for child in re.findall(r'(?i)\(property\s+"Sheet\s*file"\s+"([^"]+)"', path.read_text(errors="replace")):
                out.update(_files(p, path.parent / child, _seen=seen))
    return out


def _digest(obj) -> str:
    return sha_bytes(json.dumps(obj, sort_keys=True, default=str).encode())


class UnknownCheck(ProjectError):
    """A check name that isn't in the registry. Raised before anything runs or is recorded."""


def require_check(name: str) -> dict:
    """The registry entry for `name`, or a refusal that lists the checks there are."""
    spec = REGISTRY.get(name)
    if spec is None:
        raise UnknownCheck(f"no check named {name!r}. Available checks: {', '.join(sorted(REGISTRY))}")
    return spec


def run_check(p: Project, name: str, *, variant: str | None = None) -> Evidence:
    # An unknown name is refused and deliberately not recorded. No check ran and no input was read, so
    # there are no bytes for evidence to stand on, and an entry would be evidence of nothing. It could
    # never read as a pass either way, but an error filed under a typo would add a ledger name that no
    # gate resolves. A gated name with no check is already reported by gate_state as "unknown", which
    # hands it to a person, so leaving the ledger untouched is the honest record.
    spec = require_check(name)
    active_var = str(variant if variant is not None else (p.section("variant").get("active") or ""))
    start = time.time()
    try:
        o = spec["fn"](p)
    except Exception as e:  # noqa: BLE001 - a tool crash is evidence too, never a pass
        # It read no design input it can name, but it ran this logic on these tools: a new version or a reinstalled tool is worth a retry.
        ev = Evidence(name, ERROR, f"{type(e).__name__}: {e}"[:400], check_identity(name), seconds=round(time.time() - start, 1), variant=active_var)
        return p.ledger.append(ev)
    # Errors first, so that whoever reads the top of the list reads what's wrong rather than a note on the way to it.
    findings = sorted(p.apply_waivers(o.findings), key=lambda f: f.severity != "error")
    live = [f for f in findings if not f.waived_by]
    errors = [f for f in live if f.severity == "error"]
    warnings = [f for f in live if f.severity != "error"]
    status = FAIL if errors else WARN if warnings else PASS
    summary = o.summary or (f"{len(errors)} error(s), {len(warnings)} warning(s), "
                            f"{len(findings) - len(live)} waived")
    ev = Evidence(name, status, summary, {**o.inputs, **check_identity(name)}, o.metrics, [asdict(f) for f in findings],
                  o.tools, o.artifacts, round(time.time() - start, 1), variant=active_var)
    return p.ledger.append(ev)


# ---------------------------------------------------------------- capture

@check("capture", "capture", tools=("ato",))
def capture(p: Project) -> Outcome:
    """Compile the atopile source into the KiCad board, when the design is written in ato."""
    cfg = p.section("capture")
    if cfg.get("kind") != "atopile":
        raise RuntimeError("capture needs capture.kind: atopile in edaloop.yaml")
    tp = toolchain.paths()
    build = cfg.get("build", "default")
    # Parts come from the local pcbparts catalogue, since atopile's hosted service is gone.
    with parts_api.Running() as parts:
        r = toolchain.run([tp["ato"], "build", "--build", build], cwd=p.root,
                          env={**toolchain.ato_env(), "ATO_SERVICES_COMPONENTS_URL": parts.url}, timeout=1800)
    log = p.work / "ato_build.log"
    log.write_text(r.stdout + r.stderr)
    findings = []
    if r.returncode != 0:
        tail = [ln.strip() for ln in (r.stdout + r.stderr).splitlines() if ln.strip()][-1:]
        findings.append(Finding("capture:build_failed", " ".join(tail)[:300]))
    sources = sorted(p.root.glob("*.ato"))
    return Outcome({**_files(p, *sources), **_files(p, p.root / "ato.yaml")},
                   {"source_files": len(sources)}, findings, {"atopile": "ato"},
                   [str(log.relative_to(p.root))], "built" if r.returncode == 0 else "")


# ---------------------------------------------------------------- verify

@check("schematic_readability", "verify", version=2)
def schematic_readability(p: Project) -> Outcome:
    """Check populated symbols against declared identities, flag coincident field anchors, and audit sheet utilization."""
    from . import schematic as sch_mod
    from .pcbfile import _child, _children, _val, parse_sexpr

    inputs = _files(p, p.cfg_path, p.board, p.schematic)
    cfg = p.section("schematic_readability")
    expected = cfg.get("parts", {})
    min_util = cfg.get("min_utilization")
    findings, seen = [], set()
    count = 0
    value_ok = 0
    mpn_checked = 0
    mpn_ok = 0
    sheet_utils: dict[str, dict] = {}

    def properties(node):
        return {field[1]: field for field in _children(node, "property")}

    board = {}
    for fp in _children(parse_sexpr(p.board.read_text()), "footprint"):
        props = properties(fp)
        if "Reference" in props:
            board[props["Reference"][2]] = {key: field[2] for key, field in props.items()}
    for name, digest in inputs.items():
        if not name.endswith(".kicad_sch") or digest == ABSENT:
            continue
        page = parse_sexpr((p.root / name).read_text())
        util = sch_mod.sheet_utilization(page)
        if util is not None:
            sheet_utils[name] = util
            if util["out_of_bounds"]:
                findings.append(Finding(
                    f"sheet:out_of_bounds:{name}",
                    f"{name}: schematic elements extend outside declared {util['paper']} sheet bounds {util['paper_mm']}",
                    "warning",
                ))
            if min_util is not None and util["utilization"] < float(min_util) - 1e-6:
                findings.append(Finding(
                    f"sheet:utilization_low:{name}",
                    f"{name}: sheet utilization {util['utilization']:.1%} on {util['paper']} is below {float(min_util):.0%}",
                    "warning",
                ))
            elif min_util is None and util["paper"] in ("A2", "A1", "A0") and util["utilization"] < 0.05:
                findings.append(Finding(
                    f"sheet:utilization_low:{name}",
                    f"{name}: oversized {util['paper']} sheet has only {util['utilization']:.1%} utilization; use a smaller sheet",
                    "warning",
                ))
        anchors = {}

        def anchor(node, label, anchors=anchors, name=name):
            at = _child(node, "at")
            if at:
                point = tuple(float(v) for v in at[1:3])
                if point in anchors:
                    findings.append(Finding(f"sheet:collision:{name}:{label}",
                                            f"{name}: {label} shares {point} with {anchors[point]}", "warning"))
                anchors[point] = label

        for kind in ("label", "global_label", "hierarchical_label"):
            for label in _children(page, kind):
                anchor(label, label[1])
        for symbol in _children(page, "symbol"):
            fields = properties(symbol)
            ref = fields.get("Reference", ["", "", ""])[2]
            if not ref or ref.startswith("#") or _val(symbol, "in_bom") == "no" or _val(symbol, "dnp") == "yes":
                continue
            seen.add(ref)
            count += 1
            for key in ("Reference", "Value", "MPN", "Footprint"):
                field = fields.get(key, [])
                value = field[2].strip() if field else ""
                want = expected.get(ref, {}).get(key.lower())
                pcb = board.get(ref, {}).get(key)
                if key == "Footprint" and not want:
                    continue
                if key == "MPN" and not (want or pcb or value or re.match(r"^(U|J|Q|D|FL|Y|X|K|T)\d", ref)):
                    continue
                tag = f"sheet:{ref}:{key}"
                bad_val = value.upper() in ("", "?", "-", "TBD", "TBC", "UNKNOWN", "N/A") or "${" in value or (key != "Reference" and value == ref)
                if bad_val:
                    findings.append(Finding(tag + ":missing", f"{ref} needs a resolved {key}"))
                if any(v and str(v).strip() != value for v in (want, pcb)):
                    findings.append(Finding(tag + ":mismatch", f"{ref} {key} {value!r} disagrees with design or board"))
                hidden_field = False
                if field and key != "Footprint":
                    effects = _child(field, "effects") or []
                    if "hide" in effects or _val(effects, "hide") == "yes" or _val(field, "hide") == "yes":
                        hidden_field = True
                        findings.append(Finding(tag + ":hidden", f"{ref} {key} is hidden"))
                    else:
                        anchor(field, f"{ref}.{key}")
                if key == "Value" and not bad_val and not hidden_field:
                    value_ok += 1
                if key == "MPN":
                    mpn_checked += 1
                    if not bad_val and not hidden_field:
                        mpn_ok += 1
    for ref in sorted(set(expected) - seen):
        findings.append(Finding(f"sheet:absent:{ref}", f"{ref} missing from populated symbols"))
    if not count or any(k.endswith(".kicad_sch") and v == ABSENT for k, v in inputs.items()):
        findings.append(Finding("sheet:incomplete", "Missing schematic sheet or no populated symbols"))
    metrics = {
        "symbols": count,
        "value_coverage": round(value_ok / count, 4) if count else 0.0,
        "mpn_coverage": round(mpn_ok / mpn_checked, 4) if mpn_checked else 1.0,
        "sheets": sheet_utils,
    }
    return Outcome(inputs, metrics, findings)


@check("project_files", "verify")
def project_files(p: Project) -> Outcome:
    """The board must travel with its .kicad_pro, or DRC silently applies KiCad's default rules."""
    findings = []
    if not p.project_file.exists():
        findings.append(Finding("project_files:no_kicad_pro",
                                f"{p.project_file.name} is missing, so DRC would run on default rules"))
    lib = p.board.parent / "fp-lib-table"
    if not lib.exists():
        findings.append(Finding("project_files:no_fp_lib_table",
                                "no project fp-lib-table: library checks may report false footprint issues",
                                "warning"))
    found = stand_in_footprints(p.board) if p.board.exists() else []
    for part in found:
        if part["assumed"]:
            findings.append(Finding(f"project_files:stand_in:{part['ref']}",
                                    f"{part['ref']} is placed on edaloop's stand-in {part['footprint']}, a guessed package and not the maker's land pattern. "
                                    "Rebuild with the real library in --footprints, or have a person waive this with a name and a reason"))
        else:
            findings.append(Finding(f"project_files:stand_in:{part['ref']}",
                                    f"{part['ref']} is placed on edaloop's stand-in {part['footprint']}, a copy of another library's footprint, not checked "
                                    "against the maker's drawing", "warning"))
    return Outcome(_files(p, p.board, p.project_file, lib), {"stand_in_footprints": found}, findings=findings)


def stand_in_footprints(board_path: Path) -> list[dict]:
    """Footprints on a board that came from edaloop's bundled stand-ins, read from the descr each carries onto the board."""
    from .boardgen import STAND_IN
    out = []
    for node in Board(board_path).tree:
        if not (isinstance(node, list) and node and node[0] == "footprint"):
            continue
        descr = next((str(x[1]) for x in node if isinstance(x, list) and len(x) > 1 and x[0] == "descr"), "")
        if not descr.startswith(STAND_IN):
            continue
        ref = next((str(x[2]) for x in node if isinstance(x, list) and len(x) > 2 and x[0] == "property" and x[1] == "Reference"), "?")
        out.append({"ref": ref, "footprint": str(node[1]), "assumed": "ASSUMED" in descr})
    return sorted(out, key=lambda x: x["ref"])


PROJECT_EXCLUDED = " (excluded in the KiCad project, with no name or reason, so not waived)"


def project_drc_exclusions(path: Path) -> set[tuple[str, frozenset]]:
    """The DRC violations a .kicad_pro excludes, as (type, the uuids of the items it names). KiCad keys each "type|x|y|uuid|uuid", with
    the marker's position in nm and a zero uuid for a missing second item. A project that can't be read excludes nothing."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return set()
    rows = ((data.get("board") or {}).get("design_settings") or {}).get("drc_exclusions") or []
    out = set()
    for row in rows:
        key = row[0] if isinstance(row, list) and row else row
        parts = str(key).split("|")
        if len(parts) >= 4:
            out.add((parts[0], frozenset(u for u in parts[3:] if u.strip("0-"))))
    return out


@check("drc", "verify", version=2, tools=("kicad_cli",))
def drc(p: Project) -> Outcome:
    """KiCad DRC. kicad-cli is the only DRC authority: circuitRF's import carries no rules."""
    out = p.work / "drc.json"
    tp = toolchain.paths()
    cmd = [tp["kicad_cli"], "pcb", "drc", "--format", "json", "--severity-all", "-o", out, p.board]
    if p.schematic:
        cmd.insert(3, "--schematic-parity")
    # KiCad's DRC isn't always repeatable: an 8-layer board gave 1,622 or 1,623 on one file, and 1,139 or 1,180 with refill.
    repeats = int(p.section("drc").get("repeat", 1))
    # Refill by default: copper added since the last fill reads as false shorts against a stale one.
    if p.section("drc").get("refill_zones", True):
        cmd.insert(3, "--refill-zones")
    d, counts_seen = None, []
    for _ in range(max(repeats, 1)):
        out.unlink(missing_ok=True)
        r = toolchain.run(cmd, timeout=900)
        if r.returncode != 0 or not out.exists():
            raise RuntimeError(f"kicad-cli drc failed with exit {r.returncode}: {r.stderr.strip()[-300:]}")
        this = json.loads(out.read_text())
        counts_seen.append(len(this["violations"]))
        if d is None or len(this["violations"]) > len(d["violations"]):
            d = this                # the worst run is the evidence
    findings = []
    excluded = project_drc_exclusions(p.project_file)
    in_project = missed = 0
    for v in d["violations"]:
        # Every item, not just the first: which side is on no net, or is a hole, decides what the violation means.
        where = " and ".join(i.get("description", "")[:70] for i in v.get("items", []))
        sev = "error" if v["severity"] == "error" else "warning"
        message = f"{v['description']} - {where}"
        # The KiCad project excludes it. kicad-cli applies an exclusion only where its marker still sits, and a KiCad that places the
        # marker elsewhere misses it, so it's also matched by the items it names. Either way it has no name and no reason, so it stands.
        mine = (v["type"], frozenset(i["uuid"] for i in v.get("items", []) if i.get("uuid"))) in excluded
        if v.get("excluded") or mine:
            in_project += 1
            missed += not v.get("excluded")
            message = message[:240 - len(PROJECT_EXCLUDED)] + PROJECT_EXCLUDED
        findings.append(Finding(f"drc:{v['type']}", message[:240], sev))
    open_nets = collections.Counter()
    for v in d["unconnected_items"]:
        names = [m[1] for m in (re.search(r"\[([^\]]+)\]", i.get("description", "")) for i in v.get("items", [])) if m]
        name = names[0] if names else "?"
        open_nets[name] += 1
        where = " to ".join(i.get("description", "")[:60] for i in v.get("items", []))
        findings.append(Finding("drc:unconnected", f"{name}: {v['description']} - {where}"[:240]))
    for v in d["schematic_parity"]:
        findings.append(Finding(f"drc:parity:{v['type']}", v["description"][:240]))
    if len(set(counts_seen)) > 1:
        findings.append(Finding("drc:not_repeatable", f"identical input gave {counts_seen} violations; the worst is reported", "warning"))
    counts = collections.Counter(v["type"] for v in d["violations"])
    # KiCad won't fill a zone on a board whose outline doesn't close, so a refill empties every pour and its nets read as open.
    # Those opens are about the outline, not the copper, and saying so keeps them from being chased as routing faults.
    refill_blocked = "--refill-zones" in cmd and counts.get("invalid_outline", 0) > 0
    if refill_blocked:
        findings.insert(0, Finding("drc:refill_blocked", f"the board outline isn't a closed shape ({counts['invalid_outline']} invalid_outline), so KiCad "
                                   f"couldn't refill the zones. The {len(d['unconnected_items'])} unconnected item(s) may only be pours left empty: "
                                   "close the outline first"))
    metrics = {"runs": counts_seen, "violations": len(d["violations"]), "unconnected": len(d["unconnected_items"]),
               "parity": len(d["schematic_parity"]), "by_type": dict(counts), "open_nets": dict(open_nets.most_common()), "refill_blocked": refill_blocked,
               "excluded_in_project": in_project, "exclusions_kicad_missed": missed}
    # kicad-cli also reads the board's custom rules file when there is one, so its bytes, or that there's none, are part of the evidence.
    rules_file = p.board.with_suffix(".kicad_dru")
    return Outcome({**_files(p, p.board, p.project_file, rules_file, p.schematic), "drc_config": _config(p, "drc_config")}, metrics, findings,
                   {"kicad-cli": d.get("kicad_version", "")}, [str(out.relative_to(p.root))])


@check("rf_reference", "verify")
def rf_reference(p: Project) -> Outcome:
    """Nothing but ground crosses the plane under an RF line. DRC allows it, and the line's impedance doesn't survive it."""
    cfg = p.section("route")
    ref_layers = set(cfg.get("reference_layers") or ["In1.Cu"])
    ground = set(cfg.get("keep_nets") or ["GND"])
    margin = float(cfg.get("reference_margin_mm", 1.0))
    board = Board(p.board)
    nets = set(_chain_nets(p))
    rf = [t for t in board.tracks if t.net in nets and t.kind != "via"]
    intruders = [t for t in board.tracks if t.layer in ref_layers and t.kind != "via" and t.net not in ground]
    findings = _no_rf_copper("rf_reference", nets, rf)
    for t in intruders:
        for line in rf:
            if _segments_within(t, line, margin + t.width / 2 + line.width / 2):
                findings.append(Finding(f"rf_reference:{line.net}",
                                        f"{t.net} on {t.layer} runs under {line.net}, near ({t.start[0]:.2f}, {t.start[1]:.2f})"))
                break
    other = sum(math.dist(t.start, t.end) for t in intruders)
    return Outcome({**_files(p, p.board), **_chain_files(p), "route_config": _config(p, "route_config")},
                   {"crossings": len(findings), "non_ground_on_reference_mm": round(other, 2)}, findings)


@check("rf_layout", "verify", needs_board=True, version=2, tools=("kicad_python", "kicad_cli", "ipc_python"))
def rf_layout(p: Project) -> Outcome:
    """What RF reviews keep finding and DRC can't: the fence, the plane across a trace's width, pad gaps, limiter ground, supply on top, taps and bypass order."""
    from . import ground, rf_rules
    cfg = {**p.section("rf_layout")}
    cfg.setdefault("eps_eff", (p.section("rf").get("impedance") or {}).get("eps_eff", 3.25))
    src = p.root / p.section("rf")["chains"]
    chains = _chains(p)
    reference = (p.section("route").get("reference_layers") or ["In1.Cu"])[0]
    board = Board(p.board)
    filled = p.work / "rf_layout_filled.kicad_pcb"
    thermal.fill_copy(p.board, filled)
    facts = ground._facts(p.board, p.work)
    covered = p.work / "plane_coverage.json"
    ground._op("plane_coverage", filled, ",".join(c[0] for c in chains), reference, covered)
    parts = {}
    described = p.root / "board_description.yaml"
    if described.exists():
        bench = yaml.safe_load(described.read_text())
        footprints = (bench.get("layout") or {}).get("footprints") or {}
        parts = {r: {**(v or {}), "footprint": footprints.get(r, "")} for r, v in (bench.get("parts") or {}).items()}
        chains = bench.get("chain") or chains      # a bias stack is listed with the RF chains so it's laid straight, but it isn't an RF line
    hops = p.section("em_hops").get("band_ghz")
    band = tuple(hops) if hops else (float((p.section("rf").get("impedance") or {}).get("max_freq_ghz", 3.0)),) * 2
    metrics, found = rf_rules.audit(board.tracks, facts, chains, p.section("power").get("rails") or [], parts, band, reference,
                                    json.loads(covered.read_text()), len(board.copper_thickness_um()) or 2, cfg)
    rf_nets = {row[0] for row in chains}
    found = [(f.id, f.message, f.severity) for f in _no_rf_copper("rf_layout", rf_nets, [t for t in board.tracks if t.net in rf_nets and t.kind != "via"])] + list(found)
    return Outcome({**_files(p, p.board, src, described), "rf_layout_config": _config(p, "rf_layout_config"),
                    "rf_config": _config(p, "rf_config"), "power_config": _config(p, "power_config"),
                    "em_hops_config": _config(p, "em_hops_config"), "route_config": _config(p, "route_config")},
                   metrics, [Finding(*f) for f in found])


@check("erc", "verify", tools=("kicad_cli",))
def erc(p: Project) -> Outcome:
    """KiCad ERC over the whole schematic hierarchy."""
    if not p.schematic:
        raise RuntimeError("edaloop.yaml names no schematic")
    out = p.work / "erc.json"
    r = toolchain.run([toolchain.paths()["kicad_cli"], "sch", "erc", "--format", "json", "--severity-all",
                       "-o", out, p.schematic], timeout=600)
    if r.returncode != 0 or not out.exists():
        raise RuntimeError(f"kicad-cli erc failed: {r.stderr.strip()[-300:]}")
    d = json.loads(out.read_text())
    findings = []
    for sheet in d["sheets"]:
        for v in sheet["violations"]:
            sev = "error" if v["severity"] == "error" else "warning"
            findings.append(Finding(f"erc:{v['type']}", v["description"][:240], sev))
    sheets = list(p.schematic.parent.glob("*.kicad_sch"))
    return Outcome(_files(p, *sheets, p.project_file), {"violations": len(findings)}, findings,
                   {"kicad-cli": d.get("kicad_version", "")}, [str(out.relative_to(p.root))])


_RF_PATH_DRIVER = """
import json, sys
sys.path.insert(0, sys.argv[1])
sys.dont_write_bytecode = True
import rf_path
chains, _, _ = rf_path.load_chains(sys.argv[3])
print(json.dumps(rf_path.measure(rf_path.Board(sys.argv[2]), chains), default=str))
"""


def _no_rf_copper(check: str, nets, rf_tracks) -> list[Finding]:
    """An RF check with no RF copper to read has measured nothing, and must say so rather than pass."""
    unrouted = sorted(set(nets) - {t.net for t in rf_tracks})
    if not unrouted:
        return []
    return [Finding(f"{check}:unrouted", f"no copper on {len(unrouted)} RF net(s), so nothing was measured there: "
                    + ", ".join(unrouted[:8]) + (" and more" if len(unrouted) > 8 else "") + ". Route the board first")]


def _segments_within(a, b, limit: float) -> bool:
    """True if two straight tracks pass within a distance, checked by sampling the shorter span."""
    def dist(px, py, s):
        dx, dy = s.end[0] - s.start[0], s.end[1] - s.start[1]
        u = max(0.0, min(1.0, ((px - s.start[0]) * dx + (py - s.start[1]) * dy) / ((dx * dx + dy * dy) or 1e-12)))
        return math.hypot(s.start[0] + u * dx - px, s.start[1] + u * dy - py)
    steps = max(2, int(math.dist(a.start, a.end) / max(limit, 0.05)) + 1)
    for i in range(steps + 1):
        u = i / steps
        if dist(a.start[0] + u * (a.end[0] - a.start[0]), a.start[1] + u * (a.end[1] - a.start[1]), b) <= limit:
            return True
    return False


def _chains(p: Project) -> list:
    from .scripts.kicad_pcb import load_chains
    return load_chains(p.root / p.section("rf")["chains"])[0]


def _chain_nets(p: Project) -> list[str]:
    return [c[0] for c in _chains(p)]


def _chain_files(p: Project) -> dict[str, str]:
    """The chain spec as an input. A check that reads the RF net list must go stale when the list changes."""
    chains = p.section("rf").get("chains")
    return _files(p, p.root / chains) if chains else {}


@check("rf_path", "verify")
def rf_path(p: Project) -> Outcome:
    """Each RF net measured against its spanning-tree floor. DRC cannot see any of this."""
    cfg = p.section("rf")
    chains = p.root / cfg["chains"]
    r = toolchain.run([sys.executable, "-c", _RF_PATH_DRIVER, Path(__file__).with_name("scripts"), p.board, chains], timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"rf_path failed: {r.stderr.strip()[-300:]}")
    rows = json.loads(r.stdout)
    max_over = float(cfg.get("max_over_pct", 5.0))
    findings = []
    floor = routed = vias = 0.0
    for row in rows:
        net = row["net"]
        if row.get("missing"):
            findings.append(Finding(f"rf_path:{net}:missing", f"{net}: pad {row['missing']} not found"))
            continue
        floor += row.get("floor") or 0
        routed += row.get("routed") or 0
        vias += row.get("vias") or 0
        if row.get("off_bad"):
            findings.append(Finding(f"rf_path:{net}:off_axis",
                                    f"{net}: pads off axis by {row.get('off')} mm - fix placement, not routing"))
        if row.get("vias"):
            findings.append(Finding(f"rf_path:{net}:vias", f"{net}: {row['vias']} via(s) in an RF net"))
        if row.get("floor") and row.get("routed") is not None:
            over = 100 * (row["routed"] / row["floor"] - 1)
            if row["routed"] == 0:
                findings.append(Finding(f"rf_path:{net}:unrouted", f"{net}: no copper measured"))
            elif over > max_over:
                findings.append(Finding(f"rf_path:{net}:over_floor",
                                        f"{net}: {over:.1f}% over its floor of {row['floor']:.2f} mm"))
    metrics = {"floor_mm": round(floor, 3), "routed_mm": round(routed, 3), "vias": int(vias),
               "nets": len(rows), "over_pct": round(100 * (routed / floor - 1), 2) if floor else None}
    return Outcome(_files(p, p.board, chains), metrics, findings, {"rf_path": "scripts/rf_path.py"})


def placement_critique(p: Project, board_path: Path | None = None):
    """The placement critic on the project's board, or on another placement of it, with the project's chains and limits."""
    from . import placement
    from .scripts.kicad_pcb import Board as GeometryBoard
    from .scripts.kicad_pcb import load_chains
    named = p.section("rf").get("chains")
    if not named:
        raise ProjectError("edaloop.yaml names no RF chains (rf.chains), so there's no RF path to judge. "
                           "`edaloop build` writes them, or list each RF net's entry and exit pad in a chains file")
    if not (p.root / named).is_file():
        raise ProjectError(f"the RF chains file {named} named in edaloop.yaml isn't there")
    board = Path(board_path) if board_path else p.board
    if not board.is_file():
        raise ProjectError(f"the board {board} isn't there")
    chains, width, net_width = load_chains(p.root / named)
    described = p.root / "board_description.yaml"
    parts = (yaml.safe_load(described.read_text()) or {}).get("parts") or {} if described.exists() else {}
    route_cfg = p.section("route")
    layers = len(route_cfg.get("power_layers") or ["F.Cu", "B.Cu"])
    cfg = {"ground_nets": list(p.section("placement").get("ground_nets") or ["GND"]), **p.section("placement")}
    return placement.critique(GeometryBoard(str(board)), chains, width, net_width,
                              max_over_pct=float(p.section("rf").get("max_over_pct", 5.0)), parts=parts, route_layers=layers, cfg=cfg)


# Version 2: RF findings name the parts on the hop, so a waiver bound to a version 1 message no longer matches it.
@check("placement", "place", version=2)
def placement_check(p: Project) -> Outcome:
    """What a placed board will cost to route, read before routing: each RF net's shortest path around the pads against its
    floor, dedicated pins whose escapes cross, other nets that must cross an RF line beside a limiter, and RUDY congestion."""
    c = placement_critique(p)
    described = p.root / "board_description.yaml"
    return Outcome({**_files(p, p.board, described), **_chain_files(p), "placement_config": _config(p, "placement_config"),
                    "rf_config": _config(p, "rf_config"), "route_config": _config(p, "route_config")},
                   c.metrics, [Finding(*f) for f in c.findings])


def rf_baseline_path(p: Project) -> Path:
    """Where RF copper's baseline lives: beside edaloop.yaml, so that it is committed with the project.

    It is not configurable. Pointing the check at a new file would be a way to start a new baseline unseen.
    """
    return p.root / "rf_baseline.json"


@check("rf_preserved", "verify")
def rf_preserved(p: Project) -> Outcome:
    """RF copper and ground vias are held to the baseline: a fixed wire is only a cost to Freerouting, not a wall."""
    base, legacy = rf_baseline_path(p), p.root / ".edaloop" / "rf_baseline.json"
    key, legacy_key = str(base.relative_to(p.root)), str(legacy.relative_to(p.root))
    nets = _chain_nets(p)
    board = Board(p.board)
    now = board.copper_items(nets)
    cfg = p.section("route")
    ground_nets = list(cfg.get("keep_nets") or ["GND"])
    inputs = lambda: {**_files(p, p.board, base), **_chain_files(p), "route_config": _config(p, "route_config")}
    # The first baseline this project recorded is the one copper is held to. Deleting or rewriting the file
    # mustn't quietly move the reference to wherever a router left the copper. Older projects kept it in .edaloop/.
    recorded = lambda ev: next((ev.inputs[k] for k in (key, legacy_key) if ev.inputs.get(k, ABSENT) != ABSENT), None)
    first = next((ev for ev in p.ledger.all() if ev.check == "rf_preserved" and recorded(ev)), None)
    findings = []
    if not base.exists() and legacy.exists():
        # The baseline moves beside edaloop.yaml, where it is committed with the project and outlives .edaloop/.
        base.write_bytes(legacy.read_bytes())
    if not base.exists():
        base.write_text(json.dumps({"rf": now, "ground_vias": board.ground_vias(ground_nets)}))
        if first is None:
            return Outcome(inputs(), {"nets": len(nets), "ground_vias": board.ground_vias(ground_nets)},
                           summary=f"baseline recorded for {len(nets)} RF nets in {key}. Commit it with the project")
    if first is not None and sha_file(base) != recorded(first):
        findings.append(Finding("rf_preserved:baseline_changed",
                                f"{key} is not the baseline first recorded on {first.when}, so the copper is no longer held to it. "
                                "Restore that file, or have a person waive rf_preserved:baseline_changed with a name and a reason"))
    old = json.loads(base.read_text())
    delta = compare_copper(old["rf"], now)
    max_added = float(cfg.get("max_rf_added_mm", 0.01))
    findings += [Finding(f"rf_preserved:{n}:lost", f"{n}: {c} baseline RF item(s) gone or moved") for n, c in delta["lost"].items()]
    if delta["added_mm"] > max_added:
        findings.append(Finding("rf_preserved:added", f"{delta['added_mm']} mm of new copper on RF nets (limit {max_added})"))
    if delta["new_vias"]:
        findings.append(Finding("rf_preserved:vias", f"{delta['new_vias']} new via(s) on RF nets"))
    vias = board.ground_vias(ground_nets)
    if vias < old["ground_vias"]:
        findings.append(Finding("rf_preserved:ground_vias",
                                f"ground vias fell from {old['ground_vias']} to {vias}. DRC does not flag this"))
    return Outcome(inputs(), {"nets": len(nets), "lost": len(delta["lost"]),
                                              "added_mm": delta["added_mm"], "ground_vias": vias}, findings)


_IMP_T = re.compile(r"^\s*(T\d+)\s+(PASS|WARN\w*|FAIL)\s+Z0 ([\d.]+)(?:–([\d.]+))? Ω(?: \(avg ([\d.]+)\))?(?:.*?, ([\d.]+) µm,)?.*")
_IMP_DIP = re.compile(r"!\s*Z0 ([\d.]+) Ω over ([\d.]+) µm from \((-?[\d.]+), (-?[\d.]+)\) µm")


def section_rl_db(z_ohm: float, length_um: float, f_hz: float, eps_eff: float, z_ref: float) -> float:
    """Return loss of one short off-impedance section between matched lines, from its ABCD matrix."""
    theta = 2 * np.pi * f_hz * np.sqrt(eps_eff) / 299792458.0 * length_um * 1e-6
    a, d = np.cos(theta), np.cos(theta)
    b, c = 1j * z_ohm * np.sin(theta), 1j * np.sin(theta) / z_ohm
    s11 = abs((a + b / z_ref - c * z_ref - d) / (a + b / z_ref + c * z_ref + d))
    return float("inf") if s11 < 1e-12 else float(-20 * np.log10(s11))


def _unread_net_2d(p: Project, net: str, target: float, f_hz: float, eps: float) -> dict | None:
    """A net circuitRF can't read, in the 2D reference solver at its own width. None if there's no copper or no EM setup to read it by."""
    cfg = p.section("em")
    if not cfg.get("signal_layer") or not cfg.get("gap_um"):
        return None
    board = Board(p.board)
    segs = [t for t in board.tracks if t.net == net and t.kind == "segment" and t.layer == cfg["signal_layer"]]
    if not segs:
        return None
    longest = {}
    for s in segs:
        longest[s.width] = longest.get(s.width, 0.0) + math.hypot(s.end[0] - s.start[0], s.end[1] - s.start[1])
    width = max(longest, key=longest.get)
    z = _em_reference(board, {**cfg, "width_um": width * 1000})["z0_ohm"]
    length_um = sum(longest.values()) * 1000
    return {"net": net, "width_mm": width, "length_um": round(length_um, 1), "z0_ohm": z,
            "rl_db": round(section_rl_db(z, length_um, f_hz, eps, target), 1)}


PAD_LAND_EDGE_MM = 0.05     # how far outside a pad's box a section's start may sit and still be on that pad: rounding in circuitRF's um


def _pad_land(p: Project, net: str, x_um: float, y_um: float, within_mm: float = 1.0) -> str:
    """Which pad a low section sits on, when it's one. circuitRF reports y upward, and KiCad downward.

    circuitRF gives the point a section starts from, which on a long pad, such as an edge-launch SMA's 4.19 mm centre pad, is
    the pad's far edge, 2 mm from its centre. So a point on or at the edge of a pad's box is on that pad, as well as one near
    its centre."""
    x, y = x_um / 1000, -y_um / 1000
    near = []
    for q in Board(p.board).all_pads():
        if q["net"] != net:
            continue
        centre = math.hypot(q["x"] - x, q["y"] - y)
        edge = (math.hypot(max(abs(q["x"] - x) - q["hw"], 0.0), max(abs(q["y"] - y) - q["hh"], 0.0))
                if "hw" in q and "hh" in q else centre)
        if centre <= within_mm or edge <= PAD_LAND_EDGE_MM:
            near.append((edge, centre, q["name"]))
    return f", on the land of {min(near)[2]}" if near else ""


@check("impedance", "verify", version=3, tools=("circuitrf",))
def impedance(p: Project) -> Outcome:
    """circuitRF cross-section Z0 on the real copper; each local dip is priced as return loss at the top of band."""
    cfg = p.section("rf")
    imp = cfg.get("impedance") or {}
    target, tol = imp.get("target", 50), imp.get("tol", 10)
    f_hz = float(imp.get("max_freq_ghz", 3.0)) * 1e9
    min_rl = float(imp.get("min_section_rl_db", 20))
    eps = float(imp.get("eps_eff", 3.25))
    tp = toolchain.paths()
    env = toolchain.circuitrf_env()
    cells = p.work / "crf_cells"
    shutil.rmtree(cells, ignore_errors=True)
    r = toolchain.run([tp["circuitrf"], "convert", toolchain.at_poses(p.board, p.work / "at_poses"), "-o", cells, "--to", "clay"],
                      env=env, timeout=600)
    clay = toolchain.glob_one(str(cells / p.board.stem / "layout" / "*.clay"))
    if not clay:
        raise RuntimeError(f"circuitRF import failed: {r.stdout.strip()[-200:]} {r.stderr.strip()[-200:]}")
    findings, rows, worst_rl = [], [], None
    for net in imp.get("nets") or _chain_nets(p):
        # No --max-freq: circuitRF would then drop sections it judges electrically
        # short and the dips would vanish. They are all priced below instead.
        r = toolchain.run([tp["circuitrf"], "impedance", clay, "--target", target, "--tol", tol, "--net", net],
                          env=env, timeout=900)
        text = r.stdout
        for ln in text.splitlines():
            m = _IMP_T.match(ln)
            if m:
                lo = float(m[3])
                hi = float(m[4] or m[3])
                rows.append({"net": net, "status": m[2], "z_min": lo, "z_max": hi, "z_avg": float(m[5] or lo),
                             "length_um": float(m[6]) if m[6] else None})
            d = _IMP_DIP.search(ln)
            if d:
                z, length = float(d[1]), float(d[2])
                rl = section_rl_db(z, length, f_hz, eps, target)
                worst_rl = rl if worst_rl is None else min(worst_rl, rl)
                msg = (f"{net}: {z:.1f} ohm over {length:.0f} um at ({d[3]}, {d[4]}) um{_pad_land(p, net, float(d[3]), float(d[4]))}; "
                       f"return loss {rl:.1f} dB at {f_hz / 1e9:g} GHz")
                findings.append(Finding(f"impedance:{net}:section", msg, "warning" if rl >= min_rl else "error"))
    metrics = {"traces": len(rows), "z_avg_min": min((x["z_avg"] for x in rows), default=None),
               "z_avg_max": max((x["z_avg"] for x in rows), default=None), "worst_section_rl_db": worst_rl, "rows": rows}
    located = {f.id.split(":")[1] for f in findings}
    read = {x["net"] for x in rows}
    for net in imp.get("nets") or _chain_nets(p):
        if net not in read:
            # Too short to read, usually. Still not the same as measured and fine, so it stays visible.
            reading = _unread_net_2d(p, net, target, f_hz, eps)
            if reading:
                metrics.setdefault("read_in_2d", []).append(reading)
                findings.append(Finding(f"impedance:{net}:unread",
                                        f"{net}: circuitRF gave no reading. A 2D cross-section of its {reading['width_mm']} mm track, "
                                        f"{reading['length_um']:.0f} um long, reads {reading['z0_ohm']} ohm, return loss {reading['rl_db']:.1f} dB "
                                        f"at {f_hz / 1e9:g} GHz. That's the straight line only, with no pad or bend", "warning"))
            else:
                findings.append(Finding(f"impedance:{net}:unread", f"{net}: circuitRF gave no reading, so this net isn't checked here",
                                        "warning"))
    if not rows and not metrics.get("read_in_2d"):
        raise RuntimeError("circuitRF reported no traces on the chain nets, and there's no EM setup to read them in 2D")
    for row in rows:
        if row["status"] != "PASS" and row["net"] not in located:
            findings.append(Finding(f"impedance:{row['net']}:unlocated",
                                    f"{row['net']}: circuitRF says {row['status']} (min {row['z_min']} ohm) but gave no location",
                                    "warning"))
        if not target * (1 - tol / 100) <= row["z_avg"] <= target * (1 + tol / 100):
            # A neck at a fine-pitch pin is a short section, not the line's impedance, so it's priced like a dip.
            # It must be electrically short as well: a long line at the wrong impedance stays an error.
            length = row.get("length_um")
            lambda_g_um = 299792458.0 / (f_hz * eps ** 0.5) * 1e6
            rl = section_rl_db(row["z_avg"], length, f_hz, eps, target) if length else None
            short = bool(length) and length < lambda_g_um / 20 and rl >= min_rl
            detail = f"; {length:.0f} um long, return loss {rl:.1f} dB at {f_hz / 1e9:.2f} GHz" if length else ""
            findings.append(Finding(f"impedance:{row['net']}:average",
                                    f"{row['net']}: average Z0 {row['z_avg']:.1f} ohm is outside {target} ohm +/- {tol}%{detail}",
                                    "warning" if short else "error"))
    return Outcome(_files(p, p.board, p.project_file), metrics, findings, {"circuitRF": "impedance"})


SHORT_NECK_MM = 5.0


@check("power", "verify", version=6)
def power_rails(p: Project) -> Outcome:
    """Each rail's drop, via ampacity, and heating on its real copper, from stated or derived load currents with headroom margin."""
    from . import pdn_loads
    cfg = p.section("power")
    method = str(cfg.get("method", "ipc2221")).lower()
    if method not in ("ipc2221", "ipc2152"):
        raise ValueError(f"power.method must be ipc2221 or ipc2152, not {method!r}")
    board = Board(p.board)
    thickness = board.copper_thickness_um()
    findings, rows = [], {}
    default_rise = float(cfg.get("max_rise_c", 10))
    default_margin = float(cfg.get("current_margin", 1.0))
    if not cfg.get("rails"):
        # Nothing to check must not read as nothing wrong.
        findings.append(Finding("power:no_rails", "no rails are described, so no supply was checked. Add each with its source and load currents under power.rails"))
    for rail in cfg.get("rails") or []:
        net = rail["net"]
        margin = max(1.0, float(rail.get("current_margin", default_margin)))
        tracks = [t for t in board.tracks if t.net == net]
        pads = board.net_pads(net)
        # Each pad's real layers: a through-hole pad joins every copper layer, and a top pad doesn't touch the bottom.
        layer_map = power.pad_layers([x for x in board.all_pads() if x["net"] == net], list(thickness))
        derived = None
        if rail.get("loads") in ("auto", None) and (cfg.get("part_currents") or cfg.get("regulators")):
            loads, unknown, notes = pdn_loads.rail_loads(board, net, cfg, source=str(rail["source"]))
            derived = {"loads": {k: round(v, 4) for k, v in loads.items()}, "unknown": unknown, "notes": notes}
            if unknown:
                findings.append(Finding(f"power:{net}:unknown_load",
                                        f"{net}: no current is stated for {', '.join(unknown)}, so each is counted as 0 A. "
                                        "Give it under power.part_currents", "warning"))
            if not loads:
                findings.append(Finding(f"power:{net}:no_loads", f"{net}: no part on the rail has a stated current, so nothing was checked"))
        elif rail.get("loads") in ("auto", None):
            raise ValueError(f"power rail {net}: loads: auto needs power.part_currents or power.regulators")
        else:
            loads = {k: float(v) for k, v in rail["loads"].items()}
        r = power.solve_rail(net, tracks, pads, rail["source"], loads,
                             thickness_um=thickness, board_height_mm=board.board_height_mm(), pad_layer_map=layer_map,
                             method=method)
        rows[net] = {k: getattr(r, k) for k in ("connected", "drops_mv", "worst_drop_mv", "worst_rise_c", "worst_segment",
                                                "min_width_mm", "total_a", "segments", "vias", "edge_vias",
                                                "worst_via_a", "worst_via_rise_c", "via_ampacity_ok")}
        rows[net]["current_margin"] = margin
        if derived is not None:
            rows[net]["derived_loads"] = derived
        # Joined as KiCad joins it, so the rail is solved on the copper DRC passes, but said: a pad reached only through a
        # via's ring over its edge has no track into it, and the via half in the pad wicks solder.
        for e in r.edge_vias:
            findings.append(Finding(f"power:{net}:edge_via:{e['pad']}",
                                    f"{net}: {e['pad']} joins the rail through the via at ({e['via'][0]}, {e['via'][1]}), whose centre "
                                    f"is {e['off_pad_mm']} mm off the pad and whose ring overlaps its edge, with no track into the pad. "
                                    "KiCad and this check count it connected, but a via half in a pad wicks solder: run a track into "
                                    "the pad, or move the via off it", "warning"))
        pours = board.zones_on_net(net)
        rows[net]["zones"] = pours
        if r.unreached:
            kind = "warning" if pours else "error"
            findings.append(Finding(f"power:{net}:unreached", f"{net}: tracks don't reach {r.unreached}"
                                    + (f" and {pours} pour(s) on the net aren't modelled" if pours else ""), kind))
        limit = float(rail.get("max_rise_c", default_rise))
        if r.worst_rise_c > limit:
            s = r.worst_segment
            outer = s["layer"] in ("F.Cu", "B.Cu")
            need = power.track_min_width_mm(s["current_a"], limit, thickness.get(s["layer"], 35.0), outer, method)
            # IPC-2221 assumes a long track. A short neck between pads sheds its heat into them, as known-good power boards show.
            span = math.dist(s["start"], s["end"])
            findings.append(Finding(f"power:{net}:heating",
                                    f"{net}: {s['width_mm']} mm on {s['layer']} carries {s['current_a']} A, rising "
                                    f"{r.worst_rise_c} C by {method.upper()} (limit {limit} C). Needs about {need:.2f} mm" + (f". It's only {span:.1f} mm long, so read thermal_field for this one" if span < SHORT_NECK_MM else ""),
                                    "warning" if span < SHORT_NECK_MM else "error"))
        elif margin > 1.0 and r.worst_segment is not None:
            s = r.worst_segment
            outer = s["layer"] in ("F.Cu", "B.Cu")
            t_um = thickness.get(s["layer"], 35.0)
            margined_a = s["current_a"] * margin
            margined_rise = power.track_rise_c(margined_a, s["width_mm"], t_um, outer, method)
            rows[net]["margined_rise_c"] = round(margined_rise, 2)
            if margined_rise > limit:
                need = power.track_min_width_mm(margined_a, limit, t_um, outer, method)
                span = math.dist(s["start"], s["end"])
                findings.append(Finding(
                    f"power:{net}:undersized_width",
                    f"{net}: {s['width_mm']} mm on {s['layer']} passes nominal ({s['current_a']} A) but rises "
                    f"{margined_rise:.1f} C at {margin:g}x margin ({margined_a:.2f} A; limit {limit} C, needs ~{need:.2f} mm)",
                    "warning" if span < SHORT_NECK_MM else "error",
                ))
        if r.worst_via_a * margin > 0 and r.worst_via_rise_c * (margin ** (1.0 / 0.44)) > limit:
            findings.append(Finding(
                f"power:{net}:via_ampacity",
                f"{net}: worst via barrel carries {r.worst_via_a:.2f} A nominal ({r.worst_via_a * margin:.2f} A at {margin:g}x margin), "
                f"exceeding {limit} C single-via ampacity; add parallel stitching vias",
                "error",
            ))
        bn_a = float(rail.get("single_via_bottleneck_a", cfg.get("single_via_bottleneck_a", 2.0)))
        min_vias = int(rail.get("min_vias", 2))
        if r.vias > 0 and (r.total_a >= bn_a or "min_vias" in rail) and r.vias < min_vias:
            findings.append(Finding(
                f"power:{net}:single_via_bottleneck",
                f"{net}: high-current rail ({r.total_a:.2f} A) transitions layers through only {r.vias} via(s) (need >= {min_vias})",
                "error",
            ))
        max_drop = rail.get("max_drop_mv")
        margined_drop = round(r.worst_drop_mv * margin, 3)
        rows[net]["margined_drop_mv"] = margined_drop
        if max_drop is not None and r.worst_drop_mv > float(max_drop):
            findings.append(Finding(f"power:{net}:drop", f"{net}: drop {r.worst_drop_mv} mV exceeds {max_drop} mV"))
        elif max_drop is not None and margin > 1.0 and margined_drop > float(max_drop):
            findings.append(Finding(f"power:{net}:drop", f"{net}: {margin:g}x margined drop {margined_drop} mV exceeds {max_drop} mV"))
    worst = max(rows.values(), key=lambda x: x["worst_rise_c"], default=None)
    metrics = {"rails": rows, "worst_rise_c": worst["worst_rise_c"] if worst else None,
               "worst_drop_mv": max((x["worst_drop_mv"] for x in rows.values()), default=None),
               "method": f"resistor network, {'IPC-2152 baseline fit (ESTIMATE)' if method == 'ipc2152' else 'IPC-2221'}"}
    return Outcome({**_files(p, p.board), "power_config": _config(p, "power_config")}, metrics, findings)


@check("thermal_field", "verify", version=3, tools=("kicad_python", "kicad_cli", "ipc_python", "boardfield"))
def thermal_field(p: Project) -> Outcome:
    """Current and temperature solved on the real copper, pours included, for each rail in `power`. A failed solve can't pass."""
    cfg = p.section("thermal")
    rails = [{"net": r["net"], "source": r["source"], "loads": {k: float(v) for k, v in r["loads"].items()}}
             for r in p.section("power").get("rails", [])]
    if not rails:
        return Outcome({**_files(p, p.board), "power_config": _config(p, "power_config")}, {"rails": []},
                       [Finding("thermal_field:no_rails", "no rails are described, so there's no current to solve. Add them under power.rails")])
    filled = thermal.fill_copy(p.board, p.work / "thermal_filled.kicad_pcb")
    settings = {k: cfg[k] for k in ("dx_mm", "thermal_dx_mm", "sublayers", "h_w_m2k", "k_in_plane", "k_through", "ambient_c", "coupled", "via_construction") if k in cfg}
    problem = thermal.export_problem(filled, rails, cfg.get("parts"), settings)
    png = p.work / "thermal_field.png"
    o = thermal.run_field(problem, p.work / "thermal", cfg.get("backend", "cpu"), png)
    # The picture is a reading's companion, not the reading: a missing PNG leaves the measurement standing, without the plot.
    svgs = [thermal.heat_svg(png, o, problem["bbox"], filled, p.work / "thermal_field.svg", f"{p.name}: rail current only")] if png.exists() else []
    findings = []
    limit = float(cfg.get("max_rise_c", p.section("power").get("max_rise_c", 10)))
    hot = o["hotspot"]
    if hot["rise_c"] > limit:
        findings.append(Finding("thermal_field:heating", f"{hot['rise_c']:.1f} C rise on {hot['layer']} near "
                                f"({hot['x']:.1f}, {hot['y']:.1f}) mm, limit {limit} C"))
    if not o["converged"]:
        findings.append(Finding("thermal_field:not_converged", "the solve stopped before reaching its tolerance"))
    if abs(o["energy_error_pct"]) > 1.0:
        findings.append(Finding("thermal_field:energy", f"heat out differs from heat in by {o['energy_error_pct']:.2f}%"))
    drops = {}
    for r in o["rails"]:
        worst = max(r["drops_mv"].values(), default=0.0)
        drops[r["net"]] = round(worst, 3)
        if r["unreached"]:
            findings.append(Finding(f"thermal_field:{r['net']}:unreached", f"{r['net']}: copper doesn't reach {r['unreached']}"))
        if abs(r["balance_error_pct"]) > 1.0:
            findings.append(Finding(f"thermal_field:{r['net']}:balance", f"{r['net']}: power balance off by {r['balance_error_pct']:.2f}%"))
    for rail in p.section("power").get("rails", []):
        if rail.get("max_drop_mv") is not None and drops.get(rail["net"], 0) > float(rail["max_drop_mv"]):
            findings.append(Finding(f"thermal_field:{rail['net']}:drop", f"{rail['net']}: {drops[rail['net']]} mV drop exceeds {rail['max_drop_mv']} mV"))
    metrics = {"via_counts": thermal.via_counts(problem), "rise_c": round(hot["rise_c"], 3), "hotspot": hot, "drops_mv": drops, "backend": o["backend"], "device": o["device"],
               "grid": o["grid"], "seconds": round(o["timing"]["total_s"], 2), "energy_error_pct": round(o["energy_error_pct"], 4)}
    # The solve above is the copper's own heat, and the limit above is for traces. Parts get their own solve, and their own limit.
    supply = cfg.get("supply_v")
    if supply is None:
        findings.append(Finding("thermal_field:no_part_heat", "thermal.supply_v isn't set, so the parts' own heat isn't in this result, only the copper's", "warning"))
    else:
        # Each rail's own voltage, where it gives one, so a part on a regulated rail isn't charged the input's.
        stated = [{**r, "volts": x.get("volts")} for r, x in zip(rails, p.section("power").get("rails", []))]
        charged = thermal.part_heat(problem["pads"], stated, float(supply), cfg.get("part_watts"))
        heat = {r: h for r, h in charged.items() if h["watts"] > 0}
        if charged.keys() - heat.keys():
            metrics["part_current_off_board"] = {r: h["amps"] for r, h in charged.items() if r not in heat}
        if heat:
            # A person's figure for the air wins. Otherwise it's worked out for this board, as the fixed figure above only suits the copper's own tiny heat.
            x1, y1, x2, y2 = problem["bbox"]
            air = thermal.still_air_h(sum(h["watts"] for h in heat.values()), (x2 - x1) * (y2 - y1) * 1e-6, float(cfg.get("ambient_c", 25.0)))
            part_h = float(cfg.get("part_h_w_m2k", air["h_w_m2k"]))
            heated = {**problem, "parts": [*(problem.get("parts") or []), *thermal.heated_parts(problem["pads"], heat)],
                      "settings": {**problem["settings"], "h_w_m2k": part_h}}
            warm = thermal.run_field(heated, p.work / "thermal_parts", cfg.get("backend", "cpu"), p.work / "thermal_parts.png")
            if (p.work / "thermal_parts.png").exists():
                svgs.append(thermal.heat_svg(p.work / "thermal_parts.png", warm, problem["bbox"], filled, p.work / "thermal_parts.svg",
                                             f"{p.name}: with part heat (upper estimate)"))
            top = warm["hotspot"]
            metrics.update(part_heat=heat, part_watts_total=round(sum(h["watts"] for h in heat.values()), 4), part_rise_c=round(top["rise_c"], 2), part_hotspot=top,
                           part_h_w_m2k=part_h, part_method="stated DC current times its rail's volts (thermal.supply_v where a rail gives none), a regulator its drop, current reaching a connector left out, the rest all as heat, on the board under the part, in still air with no conduction out through connectors. Junction temperature is higher")
            if not warm["converged"]:
                findings.append(Finding("thermal_field:parts_not_converged", "the solve with part heat stopped before reaching its tolerance"))
            if abs(warm["energy_error_pct"]) > 1.0:
                findings.append(Finding("thermal_field:parts_energy", f"with part heat, heat out differs from heat in by {warm['energy_error_pct']:.2f}%"))
            where = f"{top['rise_c']:.1f} C rise under the parts, near ({top['x']:.1f}, {top['y']:.1f}) mm, from {metrics['part_watts_total']:.2f} W"
            part_limit = cfg.get("max_part_rise_c")
            if part_limit is None:
                findings.append(Finding("thermal_field:part_rise", f"{where}. No limit is set, so nothing is judging this. Set thermal.max_part_rise_c from your parts' ratings and enclosure", "warning"))
            elif top["rise_c"] > float(part_limit):
                findings.append(Finding("thermal_field:part_rise", f"{where}, limit {part_limit} C"))
    inputs = {**_files(p, p.board, p.project_file), "thermal_config": _config(p, "thermal_config")}
    return Outcome(inputs, metrics, findings, {"boardfield": o["device"]}, [str(x.relative_to(p.root)) for x in (png, *svgs) if x.exists()])


@check("em_fast", "route", version=2, tools=("circuitrf",))
def em_fast(p: Project) -> Outcome:
    """A quick field-solver read for routing iterations: one solver, light mesh, refined where its error estimate asks.

    It's a trend sensor between edits, within about 2% here. em_crosscheck stays the release evidence.
    """
    cfg = p.section("em")
    fast = cfg.get("fast") or {"solver": "emerge", "quality": "Draft", "adaptive_mesh": 4}
    board = Board(p.board)
    inputs = {"em_fast_config": _config(p, "em_fast_config"), "stackup": board.stackup_digest()}
    ws = _em_workspace(p, cfg, board)
    label = "fast_" + _solver_label(fast)
    layout = "cells/COUPON/layout/COUPON.clay"
    s2p, seconds = _em_run(p, cfg, ws, label, layout, fast, cache_dir=_coupon_cache_dir(cfg, board))
    zc, eff, il = _zc(s2p, float(cfg["length_um"]) / 1000, float(cfg.get("at_ghz", 3.0)) * 1e9)
    target, tol = float(cfg.get("target_ohm", 50)), float(cfg.get("tol_pct", 10))
    findings = []
    if abs(zc - target) > target * tol / 100:
        findings.append(Finding("em_fast:off_target", f"fast read {zc:.1f} ohm against {target} ohm. Confirm with em_crosscheck"))
    return Outcome(inputs, {"zc_ohm": round(zc, 2), "eps_eff": round(eff, 3), "seconds": seconds}, findings, {"solver": fast["solver"]})


@check("em_hops", "simulate", needs_board=True, version=2, tools=("circuitrf",))
def em_hops(p: Project) -> Outcome:
    """Each RF hop as routed, solved as a 2-port with its own pours and vias: what the copper adds, without the parts."""
    from . import em_hops as hops
    from . import route_classes
    cfg = p.section("em_hops")
    board = Board(p.board)
    rf_cfg = p.section("rf")
    every = route_classes._load_chains(p.root / rf_cfg["chains"])[0]
    wanted = set(cfg.get("nets") or [c[0] for c in every])
    chains = [c for c in every if c[0] in wanted]
    solver = cfg.get("solver") or {"solver": "emerge", "quality": "Accurate"}
    label = _solver_label(solver)
    points = {"fmin_ghz": cfg["band_ghz"][0], "fmax_ghz": cfg["band_ghz"][1]}

    def run_solver(ws: Path, layout: str):
        return _em_run(p, points, ws, label, layout, solver)
    results = hops.run(p, cfg, board, chains, solver, label, run_solver)
    min_rl = float(cfg.get("min_rl_db", 20))
    warn_rl = float(cfg.get("warn_rl_db", 25))
    findings = []
    unsolved = {net: m for net, m in results.items() if "unsolved" in m}
    for net, m in unsolved.items():
        findings.append(Finding(f"em_hops:{net}:unsolved", f"{net}: the solver gave no result, so this hop is unchecked: {m['unsolved']}"))
    results = {net: m for net, m in results.items() if net not in unsolved}
    if not results:
        raise RuntimeError("no hop solved. " + ("; ".join(f"{net}: {m['unsolved'][:160]}" for net, m in unsolved.items()) if unsolved else "No RF hops found"))
    for net, m in results.items():
        # A reading that rests on an assumption about the board says which, wherever it's reported.
        assumed = f". It assumes {'; '.join(m['assumed'])}" if m.get("assumed") else ""
        # All of the signal comes back and none gets through: the copper in the model isn't joined up, whatever the board does.
        if m["rl_db"] < 1.0 and m["il_max_db"] > 20.0:
            findings.append(Finding(f"em_hops:{net}:open", f"{net}: reads as an open circuit ({m['rl_db']} dB return loss, {m['il_max_db']} dB loss), so this reading is about the model and not the hop{assumed}"))
        if m.get("port_narrowed"):
            findings.append(Finding(f"em_hops:{net}:port", f"{net}: the solver narrowed a port on a tilted track, so this reading can't be trusted"))
        if m["rl_db"] < min_rl:
            findings.append(Finding(f"em_hops:{net}:return_loss", f"{net}: return loss {m['rl_db']} dB in band, under {min_rl:g} dB{assumed}"))
        elif m["rl_db"] < warn_rl:
            findings.append(Finding(f"em_hops:{net}:return_loss", f"{net}: return loss {m['rl_db']} dB in band{assumed}", "warning"))
        if m.get("assumed"):
            findings.append(Finding(f"em_hops:{net}:assumed", f"{net}: {m['rl_db']} dB return loss, {m['il_max_db']} dB loss, on a model that assumes "
                                    + "; ".join(m["assumed"]), "warning"))
    rls = [m["rl_db"] for m in results.values()]
    channels = [g for g in ([n for n in group if n in results] for group in series_groups(every)) if g]
    metrics = {"hops": results, "channels": channels, "unsolved": sorted(unsolved), "unsolved_why": unsolved, "worst_rl_db": min(rls),
               "total_il_max_db": round(max(sum(results[n]["il_max_db"] for n in g) for g in channels), 3)}
    # Each hop's Touchstone file, kept by net name where a person can find it, and a plot of them all.
    kept, out = {}, p.work / "em_hops"
    out.mkdir(parents=True, exist_ok=True)
    taken: set[str] = set()
    for net, m in results.items():
        src = m.pop("s2p", None)
        if src and Path(src).exists():
            kept[net] = shutil.copy(src, out / net_file_name(net, ".s2p", taken))
    artifacts = [str(Path(x).relative_to(p.root)) for x in kept.values()]
    if kept:
        plot = hops.sparams_svg({n: Path(x) for n, x in kept.items()}, cfg["band_ghz"][0] * 1e9, cfg["band_ghz"][1] * 1e9,
                                out / "sparams.svg", f"{p.name}: S-parameters of each RF hop ({solver['solver']}, {solver.get('quality', '')})")
        artifacts.append(str(plot.relative_to(p.root)))
    return Outcome({**_files(p, p.board), **_chain_files(p), "em_hops_config": _config(p, "em_hops_config"), "rf_config": _config(p, "rf_config")}, metrics, findings,
                   {"solver": solver["solver"]}, artifacts)


@check("em_hops_fast", "verify", needs_board=True, version=1)
def em_hops_fast(p: Project) -> Outcome:
    """Fast 2.5D quasi-static ABCD screen of each RF hop for quick iterations; run full 3D `em_hops` before release."""
    from . import em_hops as hops
    from . import route_classes
    cfg = p.section("em_hops")
    board = Board(p.board)
    every = route_classes._load_chains(p.root / p.section("rf")["chains"])[0]
    wanted = set(cfg.get("nets") or [c[0] for c in every])
    chains = [c for c in every if c[0] in wanted]
    results = hops.run_fast(p, cfg, board, chains)
    min_rl = float(cfg.get("min_rl_db", 15))
    findings = []
    solved = {}
    for net, m in results.items():
        if "unsolved" in m:
            findings.append(Finding(f"em_hops_fast:{net}:unsolved", f"{net}: {m['unsolved']}"))
        else:
            solved[net] = m
            if m["rl_db"] < min_rl:
                findings.append(Finding(f"em_hops_fast:{net}:return_loss",
                                        f"{net}: 2.5D fast screen return loss {m['rl_db']} dB < {min_rl:g} dB", "warning"))
    rls = [m["rl_db"] for m in solved.values()]
    channels = [g for g in ([n for n in group if n in solved] for group in series_groups(every)) if g]
    metrics = {
        "hops": solved,
        "channels": channels,
        "worst_rl_db": min(rls) if rls else None,
        "total_il_max_db": round(max((sum(solved[n]["il_max_db"] for n in g) for g in channels), default=0.0), 3),
        "mode": "fast_2p5d",
    }
    return Outcome({**_files(p, p.board), **_chain_files(p), "em_hops_fast_config": _config(p, "em_hops_fast_config"), "rf_config": _config(p, "rf_config")},
                   metrics, findings, {"screen": "2.5D ABCD"})


def net_file_name(net: str, suffix: str, taken: set[str]) -> str:
    """A file name for a net's own file, inside one folder. A hierarchical net is named like a path, as /RX_H/RF_4_OUT, and joined
    to a folder as it stands it would name a file outside it, so each character a file name can't safely hold becomes _. Two nets
    that come out alike, as /A/B and A_B, are told apart by a digest of the net's own name. `taken` holds the names given so far."""
    stem = re.sub(r"[^\w.+-]", "_", net).strip("._") or "net"
    name = stem + suffix
    if name.lower() in taken:
        name = f"{stem}-{hashlib.sha256(net.encode()).hexdigest()[:8]}{suffix}"
    taken.add(name.lower())
    return name


def _rule_profile(p: Project) -> tuple[Path, dict]:
    cfg = p.section("rules")
    pack = Path(cfg.get("pack") or toolchain.paths()["rule_pack"]).expanduser()
    profile = pack / cfg.get("profile", "manufacture/summit_standard.yaml")
    if not profile.exists():
        # Said plainly, since a bare FileNotFoundError reads like a fault in the board rather than a missing install.
        raise toolchain.ToolMissing(f"no fabricator rule profile at {profile}. Install the rule pack. Set rule_pack in the toolchain config, "
                                    "or rules.pack and rules.profile in edaloop.yaml. `edaloop doctor` says what it found")
    return pack, yaml.safe_load(profile.read_text())


_PAPER_SIZES_MM = {
    "A5": (210.0, 148.0),
    "A4": (297.0, 210.0),
    "A3": (420.0, 297.0),
    "A2": (594.0, 420.0),
    "A1": (841.0, 594.0),
    "A0": (1189.0, 841.0),
    "A": (279.4, 215.9),
    "B": (431.8, 279.4),
    "C": (558.8, 431.8),
    "D": (863.6, 558.8),
}
_GUARDED_DRC_RULES = (
    "annular_width",
    "clearance",
    "copper_edge_clearance",
    "courtyards_overlap",
    "drill_out_of_range",
    "hole_clearance",
    "lib_footprint_issues",
    "lib_footprint_mismatch",
    "missing_courtyard",
    "silk_edge_clearance",
    "silk_over_copper",
    "silk_overlap",
    "text_height",
    "text_thickness",
    "track_not_centered_on_via",
    "track_width",
    "unconnected_items",
)


def _kicad_3d_dirs() -> list[Path]:
    from . import boardgen
    dirs: list[Path] = []
    for env_k in ("KICAD11_3DMODEL_DIR", "KICAD10_3DMODEL_DIR", "KICAD9_3DMODEL_DIR", "KICAD8_3DMODEL_DIR", "KICAD_3DMODEL_DIR"):
        if os.environ.get(env_k):
            p = Path(os.environ[env_k]).expanduser()
            if p.is_dir() and p not in dirs:
                dirs.append(p)
    for fp_root in boardgen.standard_libs():
        cand = Path(fp_root).parent / "3dmodels"
        if cand.is_dir() and cand not in dirs:
            dirs.append(cand)
    for fallback in (Path("/Applications/KiCad/KiCad.app/Contents/SharedSupport/3dmodels"), Path("/opt/homebrew/share/kicad/3dmodels"), Path("/usr/share/kicad/3dmodels")):
        if fallback.is_dir() and fallback not in dirs:
            dirs.append(fallback)
    return dirs


def _resolve_model_path(raw: str, prj_dir: Path, model_dirs: list[Path]) -> Path | None:
    if "${KIPRJMOD}" in raw:
        p = Path(raw.replace("${KIPRJMOD}", str(prj_dir))).expanduser()
        return p if p.is_file() else None
    m = re.match(r"^\$\{([A-Za-z0-9_]+)\}/(.*)$", raw)
    if m:
        var, rel = m.group(1), m.group(2)
        if os.environ.get(var):
            cand = Path(os.environ[var]).expanduser() / rel
            if cand.is_file():
                return cand
        if "3DMODEL_DIR" in var and var.startswith("KICAD"):
            for d in model_dirs:
                cand = d / rel
                if cand.is_file():
                    return cand
        return None
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = prj_dir / p
    return p if p.is_file() else None


def _parse_fp_lib_table(tbl_path: Path) -> dict[str, Path]:
    from .pcbfile import parse_sexpr
    if not tbl_path.is_file():
        return {}
    prj_dir = tbl_path.parent
    try:
        root = parse_sexpr(tbl_path.read_text(errors="replace"))
    except Exception:  # noqa: BLE001
        return {}
    items = root[1:] if isinstance(root, list) and root and root[0] == "fp_lib_table" else (root if isinstance(root, list) else [])
    out: dict[str, Path] = {}
    for ch in items:
        if not (isinstance(ch, list) and ch and ch[0] == "lib"):
            continue
        kv = {str(c[0]): str(c[1]) for c in ch[1:] if isinstance(c, list) and len(c) >= 2}
        nm, uri = kv.get("name", ""), kv.get("uri", "")
        if not nm or not uri:
            continue
        if "${KIPRJMOD}" in uri:
            out[nm] = Path(uri.replace("${KIPRJMOD}", str(prj_dir))).resolve()
        elif not uri.startswith("${"):
            p = Path(uri).expanduser()
            out[nm] = (p if p.is_absolute() else (prj_dir / p)).resolve()
    return out


def _board_edge_bounds(tree: list) -> tuple[float, float, float, float] | None:
    pts: list[tuple[float, float]] = []
    for n in tree:
        if not (isinstance(n, list) and n and n[0] in ("gr_rect", "gr_line", "gr_poly", "gr_arc")):
            continue
        lyr = next((str(c[1]) for c in n[1:] if isinstance(c, list) and len(c) >= 2 and c[0] == "layer"), "")
        if lyr != "Edge.Cuts":
            continue
        for c in n[1:]:
            if isinstance(c, list) and len(c) >= 3 and c[0] in ("start", "end", "mid", "xy"):
                pts.append((float(c[1]), float(c[2])))
            elif isinstance(c, list) and c and c[0] == "pts":
                for pt in c[1:]:
                    if isinstance(pt, list) and len(pt) >= 3 and pt[0] == "xy":
                        pts.append((float(pt[1]), float(pt[2])))
    if not pts:
        return None
    return min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)


def _paper_dims_mm(tree: list) -> tuple[str, float, float] | None:
    pnode = next((n for n in tree if isinstance(n, list) and len(n) >= 2 and n[0] == "paper"), None)
    if not pnode:
        return None
    kind = str(pnode[1])
    portrait = "portrait" in [str(x).lower() for x in pnode[2:]]
    if kind == "User" and len(pnode) >= 4:
        return "User", float(pnode[2]), float(pnode[3])
    if kind in _PAPER_SIZES_MM:
        w, h = _PAPER_SIZES_MM[kind]
        return (kind, h, w) if portrait else (kind, w, h)
    return None


def _smd_pads_with_rot(board: Board) -> tuple[list[dict], dict[str, dict[str, float]]]:
    """Return single-sided SMD copper pads in exact local frame (`w`, `h`, `rot`) and per-footprint paste totals."""
    from .pcbfile import _child, _val, footprint_pose
    numbered = {x[1]: x[2] for x in board.tree if isinstance(x, list) and x and x[0] == "net" and len(x) > 2}
    pads_out: list[dict] = []
    paste_area_by_ref: dict[str, dict[str, float]] = {}
    for fp in board.tree:
        if not (isinstance(fp, list) and fp and fp[0] == "footprint"):
            continue
        fx, fy, frot = footprint_pose(fp)
        props = [x for x in fp if isinstance(x, list) and x and x[0] == "property" and len(x) > 2 and x[1] == "Reference"]
        ref = props[0][2] if props else (_val(fp, "fp_text") or "?")
        th = math.radians(frot)
        for pad in (x for x in fp if isinstance(x, list) and x and x[0] == "pad"):
            layers_nd = _child(pad, "layers")
            layers = [str(l) for l in (layers_nd[1:] if layers_nd else [])]
            size = _child(pad, "size")
            if not size or len(size) < 3:
                continue
            w, h = float(size[1]), float(size[2])
            if ("F.Paste" in layers or "B.Paste" in layers) and not any(l.endswith(".Cu") for l in layers):
                side = "F" if "F.Paste" in layers else "B"
                paste_area_by_ref.setdefault(ref, {})[side] = paste_area_by_ref.get(ref, {}).get(side, 0.0) + w * h
                continue
            copper = [l for l in layers if l.endswith(".Cu")]
            if not copper or (("F.Cu" in copper) == ("B.Cu" in copper)):
                continue
            pat = _child(pad, "at")
            px, py = float(pat[1]), float(pat[2])
            prot = float(pat[3]) if len(pat) > 3 else frot
            n = _child(pad, "net")
            net_name = numbered.get(n[-1], n[-1]) if n else ""
            pads_out.append({
                "ref": ref,
                "name": f"{ref}.{pad[1]}",
                "net": net_name,
                "x": round(fx + px * math.cos(th) + py * math.sin(th), 5),
                "y": round(fy - px * math.sin(th) + py * math.cos(th), 5),
                "w": w,
                "h": h,
                "rot": prot,
                "shape": str(pad[3] if len(pad) > 3 else "rect"),
                "layers": copper,
                "paste_layers": [l for l in layers if l in ("F.Paste", "B.Paste")],
            })
    return pads_out, paste_area_by_ref


def _rot_pad_edge_dist(pad: dict, vx: float, vy: float) -> float:
    """Exact distance from point `(vx, vy)` to the rotated pad rectangle (0.0 inside copper)."""
    t = math.radians(pad["rot"])
    dx, dy = vx - pad["x"], vy - pad["y"]
    u = dx * math.cos(t) - dy * math.sin(t)
    v = dx * math.sin(t) + dy * math.cos(t)
    if pad.get("shape") == "circle":
        return max(0.0, math.hypot(u, v) - min(pad["w"], pad["h"]) / 2.0)
    return math.hypot(max(abs(u) - pad["w"] / 2.0, 0.0), max(abs(v) - pad["h"] / 2.0, 0.0))


def audit_high_current_via_bottlenecks(
    board: Board,
    nets_cfg: dict[str, dict | float] | list[dict],
    *,
    min_current_a: float = 2.0,
    min_vias: int = 2,
    max_a_per_via: float = 1.5,
) -> tuple[dict, list[tuple[str, str, str]]]:
    """Audit high-current nets transitioning layers for single-via or under-paralleled via bottlenecks."""
    by_net_vias: dict[str, list] = {}
    by_net_layers: dict[str, set[str]] = {}
    for t in board.tracks:
        if not t.net:
            continue
        if t.kind == "via":
            by_net_vias.setdefault(t.net, []).append(t)
        elif t.layer:
            by_net_layers.setdefault(t.net, set()).add(t.layer)
    for z in board.zones():
        if not z["is_keepout"] and z["net"]:
            by_net_layers.setdefault(z["net"], set()).update(z["layers"])

    entries: list[tuple[str, dict]] = []
    if isinstance(nets_cfg, dict):
        for net, spec in nets_cfg.items():
            entries.append((str(net), spec if isinstance(spec, dict) else {"current_a": float(spec)}))
    else:
        for row in nets_cfg or ():
            if isinstance(row, dict) and row.get("net"):
                entries.append((str(row["net"]), row))

    findings: list[tuple[str, str, str]] = []
    summary: dict[str, dict] = {}
    for net, spec in entries:
        amps = float(spec.get("current_a", spec.get("amps", 0.0)) or 0.0)
        req_vias = max(int(spec.get("min_vias", min_vias)), math.ceil(amps / float(spec.get("max_a_per_via", max_a_per_via))) if amps > 0 else 0)
        vcount = len(by_net_vias.get(net, ()))
        layers_used = sorted(by_net_layers.get(net, set()))
        needs_check = vcount > 0 or len(layers_used) > 1 or bool(spec.get("require_vias", False))
        summary[net] = {"current_a": amps, "vias": vcount, "required_vias": req_vias, "layers": layers_used}
        if needs_check and (amps >= float(spec.get("min_current_a", min_current_a)) or "min_vias" in spec) and vcount < req_vias:
            findings.append((
                "rules:single_via_bottleneck",
                f"{net}: {amps:g} A rail has {vcount} via(s), below required {req_vias} parallel vias",
                "error",
            ))
    return summary, findings


def _rule_digest(p):
    pack, std = _rule_profile(p)
    files = [pack / "manufacture" / (name + "_rules.yaml") for name in
             ("pcb_layout", "drc", "drawing_sheet", "footprint_library", "model_3d")]
    return _digest([std, p.section("rules"), [sha_file(f) if f.is_file() else ABSENT for f in files]])


@check("rules", "verify", version=7, tools=("kicad_cli", "ocp"))
def rules(p: Project) -> Outcome:
    """Fabricator limits, layout/silkscreen/3D/sheet hygiene, and RF routing rules from the rule pack, applied to the board."""
    from . import boardgen
    pack, std = _rule_profile(p)
    cap, eng = std["published_capabilities"], std["engineering_defaults"]
    rules_cfg = p.section("rules")
    hdi_cfg = p.section("hdi")
    board = Board(p.board)
    segs = [t for t in board.tracks if t.kind != "via"]
    vias = [t for t in board.tracks if t.kind == "via"]
    hdi_mode = bool(rules_cfg.get("hdi")) or bool(hdi_cfg) or any(v.via_type in ("micro", "blind") for v in vias)
    vippo_mode = hdi_mode or bool(rules_cfg.get("vippo", False))
    hdi_caps = cap.get("hdi") or {}
    findings: list[Finding] = []

    has_layout_pack = (pack / "manufacture/pcb_layout_rules.yaml").is_file()
    has_drc_pack = (pack / "manufacture/drc_rules.yaml").is_file()
    has_sheet_pack = (pack / "manufacture/drawing_sheet_rules.yaml").is_file()
    has_fp_pack = (pack / "manufacture/footprint_library_rules.yaml").is_file()
    has_3d_pack = (pack / "manufacture/model_3d_rules.yaml").is_file()

    # 1. Minimum trace width, drill, and IPC Class 2 / Class 3 annular ring
    min_width = min((t.width for t in segs), default=None)
    min_trace_limit = (
        float(rules_cfg["min_trace_mm"]) if "min_trace_mm" in rules_cfg
        else (float(hdi_caps.get("min_trace_mm", 0.0762)) if hdi_mode else float(eng["min_trace_mm"]))
    )
    if min_width is not None and min_width < min_trace_limit - 1e-6:
        findings.append(Finding("rules:min_trace", f"narrowest track {min_width} mm is under {min_trace_limit} mm"))
    drills = [v.drill for v in vias]
    if drills:
        if hdi_mode:
            hard = float(rules_cfg.get("min_drill_mm", hdi_caps.get("microvia_drill_min_mm", 0.10)))
            pref = float(rules_cfg.get("preferred_drill_mm", hdi_caps.get("preferred_drill_mm", 0.15)))
        else:
            hard = float(rules_cfg.get("min_drill_mm", cap["mechanical_drill"]["minimum_in"] * 25.4))
            pref = float(rules_cfg.get("preferred_drill_mm", cap["mechanical_drill"]["preferred_design_mm"]))
        if min(drills) < hard - 1e-6:
            findings.append(Finding("rules:min_drill", f"via drill {min(drills)} mm is under the {hard:.3f} mm process limit"))
        elif not hdi_mode and min(drills) < pref - 1e-6:
            n = sum(d < pref - 1e-6 for d in drills)
            findings.append(Finding("rules:preferred_drill",
                                    f"{n} via(s) at {min(drills)} mm drill, under the preferred {pref} mm", "warning"))
        ring = min((v.width - v.drill) / 2 for v in vias)
        if hdi_mode:
            need = float(rules_cfg.get("min_annular_mm", hdi_caps.get("microvia_annular_min_mm", 0.05)))
            ring_cls = "HDI"
        else:
            need = float(rules_cfg.get("min_annular_mm", cap["annular_ring"]["class_2_min_in"] * 25.4))
            ring_cls = "class 2"
        if ring < need - 1e-6:
            findings.append(Finding("rules:annular_ring", f"annular ring {ring:.3f} mm is under {need:.3f} mm ({ring_cls})"))
        elif not hdi_mode and "class_3_min_in" in (cap.get("annular_ring") or {}):
            c3_need = float(cap["annular_ring"]["class_3_min_in"]) * 25.4
            if ring < c3_need - 1e-6:
                c3_sev = "error" if int(rules_cfg.get("ipc_class", 2)) >= 3 else "warning"
                findings.append(Finding("rules:class3_annular_ring",
                                        f"annular ring {ring:.3f} mm is under preferred IPC Class 3 {c3_need:.4f} mm (7 mil)", c3_sev))
    else:
        ring = None

    rf_layout_cfg = p.section("rf_layout")
    via_policy = str(rules_cfg.get("via_policy") or rf_layout_cfg.get("via_policy") or ("type_vii_vippo" if vippo_mode else "option1_hybrid"))
    ep_min_area = float(rules_cfg.get("ep_min_area_mm2", rf_layout_cfg.get("ep_min_area_mm2", 1.0)))
    dam_err_mm = float(rf_layout_cfg.get("via_mask_dam_error_mm", 0.10))
    dam_warn_mm = float(rf_layout_cfg.get("via_mask_dam_warn_mm", 0.15))

    # 2. Option-1 Via-Welding & Non-VIPPO Via-in-Pad Policy (< 1.0 mm^2 non-EP SMD vs >= 1.0 mm^2 thermal EP)
    via_in_pad_hits: list[str] = []
    via_mask_dam_hits: list[str] = []
    via_mask_dam_errs: list[str] = []
    exposed_paddle_via_count = 0
    if has_layout_pack and vias:
        from . import rf_rules as _rf_rules
        smd_rot_pads, paste_area_by_ref = _smd_pads_with_rot(board)
        paddle_paste_over: list[str] = []
        for pad in smd_rot_pads:
            area = pad["w"] * pad["h"]
            is_gnd = pad["net"] == "GND"
            is_exposed_paddle = _rf_rules.is_exposed_thermal_paddle(pad, min_area_mm2=ep_min_area)
            is_small_smd = not is_exposed_paddle
            side_ch = "F" if "F.Cu" in pad["layers"] else "B"
            paddle_drills = 0
            for v in vias:
                vx, vy = v.start
                if not (("F.Cu" in pad["layers"] and ("F.Cu" in v.layers or v.via_type == "thru")) or
                        ("B.Cu" in pad["layers"] and ("B.Cu" in v.layers or v.via_type == "thru"))):
                    continue
                ed = _rot_pad_edge_dist(pad, vx, vy)
                drill_r = v.drill / 2.0
                if not vippo_mode:
                    if is_exposed_paddle:
                        if ed <= 1e-4:
                            paddle_drills += 1
                    elif is_small_smd or not is_gnd:
                        if ed < drill_r - 1e-4:
                            via_in_pad_hits.append(f"{pad['name']}@({vx:.2f},{vy:.2f})")
                        elif is_gnd and ed < drill_r + dam_warn_mm - 1e-4 and ed - drill_r >= -1e-4:
                            dam_gap = round(ed - drill_r, 3)
                            tag = f"{pad['name']}(dam={dam_gap:.3f}mm)"
                            via_mask_dam_hits.append(tag)
                            if dam_gap < dam_err_mm - 1e-4:
                                via_mask_dam_errs.append(tag)
                elif is_exposed_paddle and ed <= 1e-4:
                    paddle_drills += 1
            exposed_paddle_via_count += paddle_drills
            if not vippo_mode and paddle_drills > 0 and area > 0:
                if pad["paste_layers"] and f"{side_ch}.Paste" in pad["paste_layers"]:
                    paddle_paste_over.append(f"{pad['name']}(100% solid)")
                elif side_ch in paste_area_by_ref.get(pad["ref"], {}):
                    ratio = paste_area_by_ref[pad["ref"]][side_ch] / area
                    if ratio > 0.75:
                        paddle_paste_over.append(f"{pad['name']}({ratio:.0%})")
        if via_in_pad_hits:
            findings.append(Finding(
                "rules:via_in_pad",
                f"{len(via_in_pad_hits)} unfilled drill(s) intrude into small or non-GND SMD pad(s) without Type VII VIPPO: "
                f"{', '.join(via_in_pad_hits[:8])}{' and more' if len(via_in_pad_hits) > 8 else ''}",
            ))
        if via_mask_dam_errs:
            findings.append(Finding(
                "rules:via_mask_dam",
                f"{len(via_mask_dam_errs)} ground-weld via(s) breach minimum {dam_err_mm:.2f} mm LPI solder-mask dam: "
                f"{', '.join(via_mask_dam_errs[:8])}",
                "error",
            ))
        elif via_mask_dam_hits:
            findings.append(Finding(
                "rules:via_mask_dam",
                f"{len(via_mask_dam_hits)} ground-weld via(s) have tight LPI mask dam (< {dam_warn_mm:.2f} mm): "
                f"{', '.join(via_mask_dam_hits[:8])}",
                "warning",
            ))
        if paddle_paste_over:
            findings.append(Finding(
                "rules:paddle_paste_ratio",
                f"{len(paddle_paste_over)} open-via exposed paddle(s) exceed 75% paste coverage (recommend 40-60% windowed stencil): "
                f"{', '.join(paddle_paste_over[:8])}",
                "warning",
            ))
        if not vippo_mode and str(rules_cfg.get("paddle_via_treatment") or "").lower() in ("type_iii", "type_iv", "bottom_tented"):
            findings.append(Finding(
                "rules:tented_paddle_via",
                "IPC-4761 Type III/IV bottom-tented paddle vias trap reflow gas and cause solder-balling/voiding; use open vias w/ 40-60% stencil or Type VII VIPPO",
                "error",
            ))
        if not vippo_mode and exposed_paddle_via_count > 0 and (
            rules_cfg.get("check_paddle_paste_drill") or rules_cfg.get("require_paddle_back_tenting")
        ):
            _ep_m, ep_findings = _rf_rules.audit_exposed_paddle_paste_and_tenting(
                board,
                min_area_mm2=ep_min_area,
                paste_min_ratio=float(rf_layout_cfg.get("paddle_paste_min_ratio", 0.40)),
                paste_max_ratio=float(rf_layout_cfg.get("paddle_paste_max_ratio", 0.60)),
                min_paste_drill_mm=float(rf_layout_cfg.get("paddle_paste_drill_clearance_mm", 0.10)),
                require_back_tenting=bool(rules_cfg.get("require_paddle_back_tenting", False)),
            )
            for fid, msg, sev in ep_findings:
                findings.append(Finding(fid, msg, sev))

    # 3. RF right-angle bends
    if p.section("rf").get("chains"):
        f_ghz = float((p.section("rf").get("impedance") or {}).get("max_freq_ghz", 0) or 0)
        rf_nets = _chain_nets(p)
        widest = max((t.width for t in segs if t.net in set(rf_nets)), default=0.0)
        small = f_ghz > 0 and widest < 299.8 / (f_ghz * 4.5 ** 0.5) / 20
        ignore_meanders = bool(rules_cfg.get("allow_tuning_meanders", False))
        for where in board.right_angles(rf_nets, ignore_meanders=ignore_meanders):
            findings.append(Finding("rules:rf_right_angle", f"90 degree or sharper bend on RF: {where}" + (f". The {widest} mm track is under a twentieth of a wavelength at {f_ghz:g} GHz, so this is minor" if small else ""),
                                    "warning" if small else "error"))

    # 4. Drawing sheet framing, non-zero board origin, and measured edge clearances
    edge_box = _board_edge_bounds(board.tree)
    min_copper_edge: float | None = None
    min_via_edge: float | None = None
    board_at_origin = False
    sheet_framed: bool | None = None
    if edge_box is not None:
        xmin, ymin, xmax, ymax = edge_box
        board_at_origin = abs(xmin) < 1e-3 or abs(ymin) < 1e-3
        if has_sheet_pack and board_at_origin and not bool(rules_cfg.get("allow_origin_zero", False)):
            findings.append(Finding(
                "rules:board_at_origin",
                f"board outline corner sits at ({xmin:.2f}, {ymin:.2f}) mm on the page origin; offset the board onto the drawing sheet",
            ))
        pdims = _paper_dims_mm(board.tree)
        if has_sheet_pack and pdims is not None:
            pname, pw, ph = pdims
            in_margins = xmin >= 10.0 - 1e-3 and ymin >= 10.0 - 1e-3 and xmax <= pw - 10.0 + 1e-3 and ymax <= ph - 10.0 + 1e-3
            hits_title = xmax > pw - 130.0 + 1e-3 and ymax > ph - 52.0 + 1e-3
            sheet_framed = bool(in_margins and not hits_title)
            if not sheet_framed and not board_at_origin:
                why = "overlaps the bottom-right title block" if hits_title else f"violates >= 10 mm sheet margins on {pname} ({pw:g}x{ph:g} mm)"
                findings.append(Finding("rules:sheet_framing", f"board outline ({xmin:.1f},{ymin:.1f})..({xmax:.1f},{ymax:.1f}) {why}"))
        if segs:
            min_copper_edge = round(min(
                min(px - xmin, xmax - px, py - ymin, ymax - py) - t.width / 2.0
                for t in segs for (px, py) in (t.start, t.end)
            ), 4)
        if vias:
            min_via_edge = round(min(
                min(v.start[0] - xmin, xmax - v.start[0], v.start[1] - ymin, ymax - v.start[1]) - v.width / 2.0
                for v in vias
            ), 4)
        edge_floor = float(rules_cfg.get("min_edge_clearance_mm", eng.get("preferred_board_edge_copper_clearance_mm", 0.254)))
        if min_copper_edge is not None and min_copper_edge < edge_floor - 1e-4:
            findings.append(Finding("rules:edge_clearance", f"copper track reaches {min_copper_edge:.3f} mm from board edge (min {edge_floor:.3f} mm)"))
        if min_via_edge is not None and min_via_edge < edge_floor - 1e-4:
            findings.append(Finding("rules:via_edge_clearance", f"via pad reaches {min_via_edge:.3f} mm from board edge (min {edge_floor:.3f} mm)"))

    # 5. .kicad_pro suppressed DRC severities & relaxed global constraints (`drc_rules.yaml`)
    if has_drc_pack and p.project_file.is_file():
        try:
            pro_data = json.loads(p.project_file.read_text(errors="replace"))
        except ValueError:
            pro_data = {}
        ds = (pro_data.get("board") or {}).get("design_settings") or {}
        pro_sevs = ds.get("rule_severities") or {}
        pro_rules = ds.get("rules") or {}
        ignored = sorted(k for k in _GUARDED_DRC_RULES if pro_sevs.get(k) == "ignore")
        if ignored:
            findings.append(Finding(
                "rules:suppressed_drc_severity",
                f"{p.project_file.name} suppresses DRC check(s) to 'ignore': {', '.join(ignored)}",
            ))
        if has_layout_pack:
            th_rule = pro_rules.get("min_text_height")
            if th_rule is not None and float(th_rule) < 0.8128 - 1e-4:
                findings.append(Finding("rules:relaxed_project_rule",
                                        f"{p.project_file.name} sets min_text_height={th_rule} mm below 0.8128 mm (32 mil)"))
            tt_rule = pro_rules.get("min_text_thickness")
            if tt_rule is not None and float(tt_rule) < 0.127 - 1e-4:
                findings.append(Finding("rules:relaxed_project_rule",
                                        f"{p.project_file.name} sets min_text_thickness={tt_rule} mm below 0.127 mm (5 mil)"))
            sc_rule = pro_rules.get("min_silk_clearance")
            if sc_rule is not None and float(sc_rule) < 0.127 - 1e-4:
                findings.append(Finding("rules:relaxed_project_rule",
                                        f"{p.project_file.name} sets min_silk_clearance={sc_rule} mm below 0.127 mm (5 mil)"))

    model_inputs = {}
    # 6. Footprints, FPID library hygiene, 3D model path resolution, and silkscreen text checks
    fp_tbl_path = p.board.parent / "fp-lib-table"
    has_fp_table = fp_tbl_path.is_file()
    fp_libs = _parse_fp_lib_table(fp_tbl_path) if has_fp_table else {}
    stock_fp_dirs = [Path(d) for d in boardgen.standard_libs()] if has_fp_table else []
    model_dirs = _kicad_3d_dirs() if (has_3d_pack and has_fp_table) else []

    bare_fpids: list[str] = []
    unresolved_libs: list[str] = []
    missing_3d: list[str] = []
    dangling_3d: list[str] = []
    model_orient_mismatches: list[str] = []
    vrml_double_scales: list[str] = []
    mount_parity_issues: list[str] = []
    hidden_refs: list[str] = []
    small_silk: list[str] = []
    thin_silk: list[str] = []
    visible_values: list[str] = []
    non90_silk: list[str] = []

    from . import fpmodel as _fpmodel
    check_model_orient = bool(rules_cfg.get("check_model_orientation", True))
    model_aspect_min = float(rules_cfg.get("model_aspect_min", 1.35))
    all_model_dirs = model_dirs or _kicad_3d_dirs()

    for node in board.tree:
        if not (isinstance(node, list) and node and node[0] == "footprint"):
            continue
        fpid = str(node[1]) if len(node) > 1 else ""
        ref = "?"
        models: list[str] = []
        model_nodes: list[tuple[str, list]] = []
        for ch in node[2:]:
            if not (isinstance(ch, list) and ch):
                continue
            if ch[0] == "property" and len(ch) >= 3:
                pname, pval = str(ch[1]), str(ch[2])
                if pname == "Reference":
                    ref = pval
                lyr = next((str(x[1]) for x in ch[3:] if isinstance(x, list) and len(x) >= 2 and x[0] == "layer"), "")
                hidden = any((isinstance(x, list) and x and x[0] == "hide" and (len(x) == 1 or x[1] == "yes")) or x == "hide" for x in ch[3:])
                eff = next((x for x in ch[3:] if isinstance(x, list) and x and x[0] == "effects"), None)
                if eff and any((isinstance(x, list) and x and x[0] == "hide" and (len(x) == 1 or x[1] == "yes")) or x == "hide" for x in eff[1:]):
                    hidden = True
                if pname == "Reference" and hidden:
                    hidden_refs.append(pval)
                if has_layout_pack and "SilkS" in lyr and not hidden and pval.strip():
                    if pname == "Value":
                        visible_values.append(ref)
                    at_p = next((x for x in ch[3:] if isinstance(x, list) and x and x[0] == "at"), None)
                    if at_p and len(at_p) >= 4 and (round(float(at_p[3])) % 360) not in (0, 90, 180, 270):
                        non90_silk.append(ref)
                    fnt = next((x for x in (eff[1:] if eff else ()) if isinstance(x, list) and x and x[0] == "font"), None)
                    if fnt:
                        sz = next((x for x in fnt[1:] if isinstance(x, list) and len(x) >= 3 and x[0] == "size"), None)
                        th = next((x for x in fnt[1:] if isinstance(x, list) and len(x) >= 2 and x[0] == "thickness"), None)
                        if sz and (float(sz[1]) < 0.8128 - 1e-4 or float(sz[2]) < 0.8128 - 1e-4):
                            small_silk.append(f"{ref}({min(float(sz[1]), float(sz[2])):.2f}mm)")
                        if th and float(th[1]) < 0.127 - 1e-4:
                            thin_silk.append(f"{ref}({float(th[1]):.3f}mm)")
            elif ch[0] == "model" and len(ch) >= 2:
                models.append(str(ch[1]))
                model_nodes.append((str(ch[1]), ch))

        mount_err = _fpmodel.check_mount_style_parity(node)
        if mount_err:
            mount_parity_issues.append(f"{ref}: {mount_err}")

        if has_fp_pack:
            if ":" not in fpid:
                bare_fpids.append(f"{ref}({fpid})")
            elif has_fp_table:
                lib_nm, mod_nm = fpid.split(":", 1)
                in_prj = lib_nm in fp_libs and (fp_libs[lib_nm] / f"{mod_nm}.kicad_mod").is_file()
                in_stock = any((sd / f"{lib_nm}.pretty" / f"{mod_nm}.kicad_mod").is_file() for sd in stock_fp_dirs)
                if not (in_prj or in_stock):
                    unresolved_libs.append(f"{ref}({fpid})")

        if has_3d_pack and has_fp_table:
            exempt = any(k in fpid for k in ("MountingHole", "TestPoint", "Fiducial")) or bool(
                re.match(r"^(?:TP|FID|MH|H)\d+$", ref, re.I)
            )
            if not exempt:
                if not models:
                    missing_3d.append(f"{ref}({fpid})")
                else:
                    for mp_raw in models:
                        model = _resolve_model_path(mp_raw, p.board.parent, model_dirs)
                        if model is None:
                            dangling_3d.append(f"{ref}->{mp_raw}")
                        elif str(model.resolve()) not in model_inputs:
                            model_inputs[str(model.resolve())] = sha_file(model)

        if check_model_orient and model_nodes:
            pad_info = _fpmodel.pad_span_and_mount(node)
            for mp_raw, mnode in model_nodes:
                model = _resolve_model_path(mp_raw, p.board.parent, all_model_dirs)
                if model is None:
                    continue
                if str(model.resolve()) not in model_inputs:
                    model_inputs[str(model.resolve())] = sha_file(model)
                orient = _fpmodel.check_model_orientation_parity(node, model, mnode, min_aspect=model_aspect_min)
                if orient is not None:
                    model_orient_mismatches.append(
                        f"{ref}(pads={orient['pad_xy'][0]}x{orient['pad_xy'][1]}mm vs 3D={orient['model_xy'][0]}x{orient['model_xy'][1]}mm)"
                    )
                mscale = _fpmodel._model_xyz(mnode, "scale", (1.0, 1.0, 1.0))
                if _fpmodel.detect_vrml_double_scale(model, mscale, (pad_info["span_x"], pad_info["span_y"])):
                    vrml_double_scales.append(f"{ref}({model.name} scale={mscale})")

    if has_layout_pack:
        for node in board.tree:
            if not (isinstance(node, list) and len(node) >= 2 and node[0] == "gr_text"):
                continue
            lyr = next((str(c[1]) for c in node[1:] if isinstance(c, list) and len(c) >= 2 and c[0] == "layer"), "")
            if "SilkS" not in lyr:
                continue
            eff = next((x for x in node[1:] if isinstance(x, list) and x and x[0] == "effects"), None)
            fnt = next((x for x in (eff[1:] if eff else ()) if isinstance(x, list) and x and x[0] == "font"), None)
            if fnt:
                sz = next((x for x in fnt[1:] if isinstance(x, list) and len(x) >= 3 and x[0] == "size"), None)
                th = next((x for x in fnt[1:] if isinstance(x, list) and len(x) >= 2 and x[0] == "thickness"), None)
                label = str(node[1])[:24]
                if sz and (float(sz[1]) < 0.8128 - 1e-4 or float(sz[2]) < 0.8128 - 1e-4):
                    small_silk.append(f"gr_text:{label}({min(float(sz[1]), float(sz[2])):.2f}mm)")
                if th and float(th[1]) < 0.127 - 1e-4:
                    thin_silk.append(f"gr_text:{label}({float(th[1]):.3f}mm)")

    if bare_fpids:
        findings.append(Finding("rules:bare_fpid", f"{len(bare_fpids)} footprint(s) missing library prefix in FPID: {', '.join(bare_fpids[:8])}"))
    if unresolved_libs:
        findings.append(Finding("rules:unresolved_footprint_lib",
                                f"{len(unresolved_libs)} footprint(s) reference unresolved/synthetic library: {', '.join(unresolved_libs[:8])}"))
    if missing_3d:
        findings.append(Finding("rules:missing_3d_model",
                                f"{len(missing_3d)} non-exempt footprint(s) missing 3D model: {', '.join(missing_3d[:8])}"))
    if dangling_3d:
        findings.append(Finding("rules:dangling_3d_model",
                                f"{len(dangling_3d)} footprint 3D model path(s) do not exist on disk: {', '.join(dangling_3d[:6])}"))
    if model_orient_mismatches:
        findings.append(Finding("rules:model_orientation_mismatch",
                                f"{len(model_orient_mismatches)} footprint 3D model(s) rotated 90 deg relative to pad span: {', '.join(model_orient_mismatches[:6])}"))
    if vrml_double_scales:
        findings.append(Finding("rules:vrml_double_scale",
                                f"{len(vrml_double_scales)} VRML model(s) apply outer ~0.3937 scale on already-scaled KiCad VRML units: {', '.join(vrml_double_scales[:6])}"))
    if mount_parity_issues:
        findings.append(Finding("rules:mount_style_parity",
                                f"{len(mount_parity_issues)} footprint(s) fail mount-style parity: {'; '.join(mount_parity_issues[:6])}"))
    if small_silk:
        findings.append(Finding("rules:silk_text_height",
                                f"{len(small_silk)} silkscreen label(s) below 0.8128 mm (32 mil): {', '.join(small_silk[:8])}"))
    if thin_silk:
        findings.append(Finding("rules:silk_text_thickness",
                                f"{len(thin_silk)} silkscreen label(s) below 0.127 mm (5 mil) stroke: {', '.join(thin_silk[:8])}"))
    if visible_values:
        findings.append(Finding("rules:silk_visible_value",
                                f"{len(visible_values)} component Value field(s) visible on silkscreen: {', '.join(visible_values[:8])}", "warning"))
    if non90_silk:
        findings.append(Finding("rules:silk_rotation",
                                f"{len(non90_silk)} silkscreen reference(s) rotated off 90-deg increments: {', '.join(non90_silk[:8])}", "warning"))

    floating = sorted(x["name"] for x in board.all_pads() if not x["net"] and not x["name"].endswith("."))
    if floating:
        findings.append(Finding("rules:pad_on_no_net",
                                f"{len(floating)} numbered pad(s) on no net, so their pins may be missing from the schematic. "
                                f"Check them against the datasheet: {', '.join(floating[:12])}{' and more' if len(floating) > 12 else ''}", "warning"))
    declared_th = board.declared_thickness_mm()
    stackup_th = board.stackup_thickness_mm()
    if declared_th is not None and stackup_th is not None:
        th_tol = float(rules_cfg.get("thickness_mismatch_tol_mm", 0.05))
        if abs(declared_th - stackup_th) > th_tol + 1e-6:
            findings.append(Finding(
                "rules:thickness_mismatch",
                f"board (general (thickness {declared_th:.3f})) disagrees with stackup layer sum "
                f"{stackup_th:.3f} mm (delta {abs(declared_th - stackup_th):.3f} mm)",
            ))
    stackup_confirmed = bool(rules_cfg.get("stackup_confirmed", False))
    metrics = {
        "pads_on_no_net": floating,
        "min_track_mm": min_width,
        "min_drill_mm": min(drills) if drills else None,
        "min_annular_mm": round(ring, 4) if ring is not None else None,
        "min_copper_to_edge_mm": min_copper_edge,
        "min_via_to_edge_mm": min_via_edge,
        "via_policy": via_policy,
        "via_in_pad_hits": via_in_pad_hits,
        "via_mask_dam_hits": via_mask_dam_hits,
        "exposed_paddle_via_count": exposed_paddle_via_count,
        "board_at_origin": board_at_origin,
        "sheet_framed": sheet_framed,
        "hidden_references": sorted(hidden_refs),
        "missing_3d_models": missing_3d,
        "dangling_3d_models": dangling_3d,
        "declared_thickness_mm": declared_th,
        "stackup_thickness_mm": stackup_th,
        "stackup_confirmed": stackup_confirmed,
        "profile": std["manufacturer"]["name"],
        "hdi_profile": hdi_mode,
    }
    from . import assembly, dru, layout_contracts, rf_rules

    dru_path = p.board.with_suffix(".kicad_dru")
    if dru_path.is_file() or rules_cfg.get("require_dru_diff_pair_max_gap"):
        if dru_path.is_file():
            rs = dru.parse_dru(dru_path)
            for code, msg, sev in dru.validate_diff_pair_gap_rules(rs, require_max=True):
                findings.append(Finding(f"rules:{code}", msg, sev))
            if rules_cfg.get("require_dru_diff_pair_max_gap") and not any(r.max_mm is not None and r.max_mm > 0 for r in rs.diff_pair_gaps):
                findings.append(Finding("rules:dru_diff_pair_gap", "companion .kicad_dru declares no diff_pair_gap (max ...) constraint"))
        else:
            findings.append(Finding("rules:dru_diff_pair_gap", "companion .kicad_dru with diff_pair_gap (max ...) constraint is missing"))

    def resolve_model(raw):
        path = _resolve_model_path(raw, p.board.parent, _kicad_3d_dirs())
        if path:
            model_inputs[str(path.resolve())] = sha_file(path)
        return path

    for code, message in assembly.audit(board, rules_cfg, edge_box, resolve_model, sha_file):
        findings.append(Finding(f"rules:{code}", message))
    if rules_cfg.get("check_edge_connector_facing"):
        for code, message in assembly.check_perimeter_connector_facing(
            board, edge_box,
            edge_reach_mm=float(rules_cfg.get("edge_connector_reach_mm", 4.0)),
            connectors_cfg=rules_cfg.get("connectors"),
        ):
            if not any(f.id == f"rules:{code}" and f.message == message for f in findings):
                findings.append(Finding(f"rules:{code}", message))
    if "solid_clearance" in rules_cfg:
        from . import solid_clearance

        try:
            for code, message in solid_clearance.audit(board, rules_cfg["solid_clearance"], resolve_model):
                findings.append(Finding(f"rules:{code}", message))
        except (ImportError, RuntimeError, ValueError, OSError) as exc:
            findings.append(Finding("rules:solid_unverified", str(exc)))
    for code, message in layout_contracts.audit(board, rules_cfg):
        findings.append(Finding(f"rules:{code}", message))
    if rules_cfg.get("hs_connectors"):
        board_pads = [
            {"ref": pd["name"].rsplit(".", 1)[0], "pad": pd["name"].rsplit(".", 1)[1] if "." in pd["name"] else "",
             "net": pd["net"], "x": pd["x"], "y": pd["y"], "w": 2 * pd["hw"], "h": 2 * pd["hh"], "rot": 0.0, "drill": 0.0}
            for pd in board.all_pads()
        ]
        _hc_m, hc_f = rf_rules.audit_hs_connector_gnd_vias(
            board.tracks, board_pads, connector_refs=rules_cfg["hs_connectors"],
            max_mm=float(rules_cfg.get("hs_connector_gnd_via_max_mm", 0.60)),
        )
        for fid, msg, sev in hc_f:
            findings.append(Finding(fid.replace("rf_layout:", "rules:"), msg, sev))
    if rules_cfg.get("high_current_vias"):
        _bn_m, bn_f = audit_high_current_via_bottlenecks(board, rules_cfg["high_current_vias"])
        for fid, msg, sev in bn_f:
            findings.append(Finding(fid, msg, sev))
    if rules_cfg.get("port_esd"):
        board_pads = [
            {"ref": pd["name"].rsplit(".", 1)[0], "pad": pd["name"].rsplit(".", 1)[1] if "." in pd["name"] else "",
             "net": pd["net"], "x": pd["x"], "y": pd["y"], "w": 2 * pd["hw"], "h": 2 * pd["hh"], "rot": 0.0}
            for pd in board.all_pads()
        ]
        _esd_m, esd_f = rf_rules.audit_port_esd_protection(
            board_pads, {}, rules_cfg["port_esd"],
            max_pf=float(rules_cfg.get("port_esd_max_pf", 0.5)),
            vrwm_margin_ratio=float(rules_cfg.get("bias_t_vrwm_margin_ratio", 1.0)),
        )
        for fid, msg, sev in esd_f:
            findings.append(Finding(fid, msg, sev))
    return Outcome({**model_inputs, **_files(p, p.board, p.project_file, fp_tbl_path, dru_path), **_chain_files(p),
                    "rule_profile": _config(p, "rule_profile"),
                    "rf_config": _config(p, "rf_config"), "hdi_config": _config(p, "hdi_config")},
                   metrics, findings, {"rule pack": str(pack.name)})


# ---------------------------------------------------------------- simulate

def _zc(s2p: Path, length_mm: float, f_hz: float) -> tuple[float, float, float]:
    """Characteristic impedance, effective permittivity and insertion loss of a uniform line."""
    n = skrf.Network(str(s2p))
    i = int(np.argmin(abs(n.f - f_hz)))
    s11, s21 = n.s[i, 0, 0], n.s[i, 1, 0]
    z0 = np.real(n.z0[i, 0])
    zc = z0 * np.sqrt(((1 + s11) ** 2 - s21 ** 2) / ((1 - s11) ** 2 - s21 ** 2))
    zc = zc if zc.real > 0 else -zc
    gl = np.arccosh((1 - s11 ** 2 + s21 ** 2) / (2 * s21))
    beta = abs(gl.imag) / (length_mm * 1e-3)
    return (float(abs(zc)), float((beta * 299792458.0 / (2 * np.pi * n.f[i])) ** 2),
            float(-20 * np.log10(abs(s21))))


def _coupon(p: Project, cfg: dict, ws: Path) -> str:
    """Write a straight line coupon with the board's own stackup and cross-section."""
    tp = toolchain.paths()
    cells = p.work / "em_cells"
    shutil.rmtree(cells, ignore_errors=True)
    toolchain.run([tp["circuitrf"], "convert", toolchain.at_poses(p.board, p.work / "at_poses"), "-o", cells, "--to", "clay"],
                  env=toolchain.circuitrf_env(), timeout=600)
    tech_src = toolchain.glob_one(str(cells / "**" / "*.ctech")) or toolchain.glob_one(str(cells / "*.ctech"))
    if not tech_src:
        import glob
        hits = glob.glob(str(cells / "**" / "*.ctech"), recursive=True)
        tech_src = hits[0] if hits else None
    if not tech_src:
        raise RuntimeError("the circuitRF import produced no technology file")
    tech = json.loads(Path(tech_src).read_text())
    signal, ground = cfg["signal_layer"], cfg["ground_layer"]
    key = {}
    for lyr in tech["Stackup"]["Layers"]:
        if lyr.get("Kind") == "Conductor" and lyr["Name"] in (signal, ground):
            key[lyr["Name"]] = lyr["DrawingLayers"][0]["Layer"]
        lyr["IsGroundReference"] = lyr["Name"] == ground     # the import never marks it
    if len(key) != 2:
        raise RuntimeError(f"layers {signal} and {ground} are not both in the stackup")
    (ws / "cells" / "COUPON" / "layout").mkdir(parents=True)
    (ws / "em").mkdir()
    (ws / ".cws").write_text(json.dumps({"FormatVersion": 2, "LibraryRefs": [], "KnownFiles": []}))
    (ws / "cells" / "tech.ctech").write_text(json.dumps(tech))
    (ws / "cells" / "COUPON" / ".ccell").write_text(json.dumps(
        {"FormatVersion": 1, "Parameters": [], "PrimaryLayout": "COUPON.clay", "IsTestBench": False,
         "Terminals": [], "NumPorts": 0}))
    w, gap, side, length = (float(cfg[k]) for k in ("width_um", "gap_um", "side_um", "length_um"))
    um = 1000
    h = w / 2
    lsig, lgnd = key[signal], key[ground]

    def rect(layer, x0, y0, x1, y1, net):
        pts = [x0, y0, x1, y0, x1, y1, x0, y1]
        return {"$type": "Poly", "Xy": [int(v * um) for v in pts],
                "Layer": {"Layer": layer, "Datatype": 0}, "Net": net}
    shapes = [
        {"$type": "Path", "Xy": [0, 0, 0, int(length * um)], "Width": int(w * um), "End": "Flush",
         "Layer": {"Layer": lsig, "Datatype": 0}, "Net": "SIG"},
        rect(lsig, -(h + gap + side), 0, -(h + gap), length, "GND"),
        rect(lsig, h + gap, 0, h + gap + side, length, "GND"),
        rect(lgnd, -(h + gap + side), 0, h + gap + side, length, "GND"),
        {"$type": "Label", "Layer": {"Layer": lsig, "Datatype": 0}, "X": 0, "Y": int(length * um), "Text": "1",
         "Height": 400000, "IsPort": True, "PortDirection": "R270"},
        {"$type": "Label", "Layer": {"Layer": lsig, "Datatype": 0}, "X": 0, "Y": 0, "Text": "2",
         "Height": 400000, "IsPort": True, "PortDirection": "R90"},
    ]
    (ws / "cells" / "COUPON" / "layout" / "COUPON.clay").write_text(json.dumps(
        {"FormatVersion": 1, "DbuPerMicron": 1000, "DisplayUnit": "Um", "SnapDbu": 0, "AngleMode": "AnyAngle",
         "TechRef": "../../tech.ctech", "Shapes": shapes, "Instances": []}))
    return "cells/COUPON/layout/COUPON.clay"


def _em_setup(name: str, layout: str, solver: dict, fmin: float, fmax: float) -> dict:
    kind = solver["solver"]
    cem = {"FormatVersion": 1, "Name": name, "LayoutRef": layout,
           "Frequency": {"StartExpr": str(fmin), "StopExpr": str(fmax), "StepExpr": "", "NumPoints": 21,
                         "Mode": "PointCount", "Kind": "Linear", "StartUnit": "GHz", "StopUnit": "GHz",
                         "StepUnit": "Hz"},
           "Solver3D": {"openems": "OpenEms", "palace": "Palace", "emerge": "Emerge"}[kind],
           "AirBox": {k: {"PaddingUm": 1500} for k in ("XMin", "XMax", "YMin", "YMax", "ZMin", "ZMax")}}
    if kind == "palace":
        cem["Palace"] = {"Quality": solver.get("quality", "Standard")}
    elif kind == "emerge":
        cem["EMerge"] = {"Quality": solver.get("quality", "Standard")}
        if solver.get("adaptive_mesh"):
            cem["EMerge"]["AdaptiveMesh"] = solver["adaptive_mesh"]
    else:
        cem["OpenEms"] = {"CellsPerWavelength": solver.get("cells_per_wavelength", 40), "MinCellUm": solver.get("min_cell_um", 8)}
    return cem


def _solver_label(s: dict) -> str:
    label = f"{s['solver']}_{s.get('quality', s.get('cells_per_wavelength', 40))}"
    return f"{label}_amr{s['adaptive_mesh']}" if s.get("adaptive_mesh") else label


_GEOMETRY_KEYS = ("signal_layer", "ground_layer", "width_um", "gap_um", "side_um", "length_um", "fmin_ghz", "fmax_ghz")


def _em_workspace(p: Project, cfg: dict, board: Board) -> Path:
    """The workspace is keyed on geometry alone, so adding or refining one solver reruns only that one."""
    geometry = {k: cfg.get(k) for k in _GEOMETRY_KEYS}
    ws = p.work / "em" / _digest([geometry, board.stackup_digest()])[:12]
    if not (ws / ".cws").exists():
        shutil.rmtree(ws, ignore_errors=True)
        ws.mkdir(parents=True)
        _coupon(p, cfg, ws)
    return ws


def _coupon_cache_dir(cfg: dict, board: Board) -> Path:
    """Global coupon result cache keyed by coupon geometry and board stackup, shared across projects."""
    base = Path(os.environ["EDALOOP_COUPON_CACHE"]).expanduser() if os.environ.get("EDALOOP_COUPON_CACHE") else (toolchain.CACHE / "coupons")
    geometry = {k: cfg.get(k) for k in _GEOMETRY_KEYS}
    return base / _digest([geometry, board.stackup_digest()])[:16]


def _solver_refusal(text: str) -> str:
    """circuitRF's own reason for writing nothing, its last `Refused:` line, said first. The log's tail, which follows, starts
    wherever 800 characters back falls, often mid-word, and a summary cut short keeps only its start."""
    line = next((ln.strip() for ln in reversed(text.splitlines()) if ln.strip().startswith("Refused:")), "")
    if not line:
        return ""
    head = ". ".join(line.split(". ")[:2]).rstrip(".")
    return f"{head[:300]}. Log: "


def _em_run(p: Project, cfg: dict, ws: Path, label: str, layout: str, s: dict, cache_dir: Path | None = None) -> tuple[Path, float | None]:
    """One solver setup. A finished result (local or cached globally for identical coupons) is reused."""
    tp = toolchain.paths()
    cem_cfg = _em_setup(label, layout, s, cfg.get("fmin_ghz", 1), cfg.get("fmax_ghz", 5))
    cem = ws / "em" / f"{label}.cem"
    if not cem.exists():
        cem.write_text(json.dumps(cem_cfg, indent=1))

    def result():
        return next(iter(sorted((ws / "results").glob(f"{label}.*.s2p"))), None) if (ws / "results").exists() else None
    s2p = result()
    if s2p is not None:
        return s2p, None
    cached = cache_dir / f"{label}.{_digest(cem_cfg)[:12]}.s2p" if cache_dir is not None else None
    if cached is not None and cached.is_file():
        (ws / "results").mkdir(parents=True, exist_ok=True)
        dst = ws / "results" / f"{label}.cached.s2p"
        shutil.copy2(cached, dst)
        return dst, None
    t0 = time.time()
    r = toolchain.run([tp["circuitrf"], "em", cem], cwd=ws, env=toolchain.circuitrf_env(), timeout=int(cfg.get("timeout_s", 7200)))
    (p.work / f"em_{label}.log").write_text(r.stdout + r.stderr)
    # Beside the result as well, since several hops can run at once and the shared log only holds the last.
    (ws / f"{label}.log").write_text(r.stdout + r.stderr)
    s2p = result()
    if s2p is None:
        text = r.stdout + r.stderr
        # Said first, since the tail of the log is mid-solve and doesn't say why it stopped. Code 137 is SIGKILL, most often the kernel out of memory.
        why = "the solver was killed by the system (code 137), most likely out of memory. " if r.returncode == 137 or "exited with code 137" in text else ""
        raise RuntimeError(f"{label}: solver produced no result: {why}{_solver_refusal(text)}{text.strip()[-800:]}")
    if cached is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache_dir / f".{label}.{os.getpid()}.tmp"
        shutil.copy2(s2p, tmp)
        os.replace(tmp, cached)
    return s2p, round(time.time() - t0, 1)


REFERENCE_AGREES_PCT = 2.0


@check("em_crosscheck", "simulate", version=3, tools=("circuitrf",))
def em_crosscheck(p: Project) -> Outcome:
    """Independent field solvers on a coupon of the board's own line, with disagreement diagnosed. One solver's number is not evidence."""
    cfg = p.section("em")
    solvers = cfg["solvers"]
    for s in solvers:
        if str(s.get("quality", "")).lower() == "draft" and not s.get("probe") and not s.get("adaptive_mesh"):
            raise RuntimeError("Palace Draft read 36.2 ohm on a 49 ohm line with no warning; it is refused here "
                               "unless marked probe: true, which keeps it out of any passing result")
    if len({s["solver"] for s in solvers}) < 2:
        raise RuntimeError("em_crosscheck needs at least two different solvers")
    missing = toolchain.em_solvers_missing(s["solver"] for s in solvers)
    if missing:
        # Before any solve, so a missing third solver doesn't cost the other two theirs first. The list is the person's: drop a solver
        # from em.solvers to run without it, as long as two different ones remain.
        raise toolchain.ToolMissing(f"em_crosscheck is set to use {', '.join(missing)}, which circuitRF reports as not installed. Install with "
                                    + " and ".join(f"`circuitrf solver install {k} --yes`" for k in missing)
                                    + ", or remove it from em.solvers in edaloop.yaml if two different solvers remain")
    board = Board(p.board)
    nets = _chain_nets(p)
    widths = sorted({t.width for t in board.tracks if t.net in nets and t.kind == "segment"})
    w_mm = float(cfg["width_um"]) / 1000
    findings = []
    if widths and not any(abs(x - w_mm) < 1e-6 for x in widths):
        findings.append(Finding("em_crosscheck:coupon_width",
                                f"coupon is {w_mm} mm but the RF nets are {widths} mm wide"))
    inputs = {"em_config": _config(p, "em_config"), "stackup": board.stackup_digest(), **_chain_files(p)}
    ws = _em_workspace(p, cfg, board)
    layout = "cells/COUPON/layout/COUPON.clay"
    cache_dir = _coupon_cache_dir(cfg, board)
    length_mm = float(cfg["length_um"]) / 1000
    f_hz = float(cfg.get("at_ghz", 3.0)) * 1e9
    results, tools = {}, {}
    for s in solvers:
        label = _solver_label(s)
        s2p, seconds = _em_run(p, cfg, ws, label, layout, s, cache_dir=cache_dir)
        zc, eff, il = _zc(s2p, length_mm, f_hz)
        results[label] = {"solver": s["solver"], "zc_ohm": round(zc, 2), "eps_eff": round(eff, 3),
                          "il_db": round(il, 3), "seconds": seconds}
        tools[label] = s["solver"]
    zs = [v["zc_ohm"] for v in results.values()]
    all_spread = 100 * (max(zs) - min(zs)) / np.mean(zs)
    max_spread = float(cfg.get("max_spread_pct", 2.0))
    target = float(cfg.get("target_ohm", 50))
    tol = float(cfg.get("tol_pct", 10))
    d = diagnose(results, target, tol, max_spread)
    agree_zs = [results[k]["zc_ohm"] for k in d["agreeing"]] if len(d["agreeing"]) >= 2 else zs
    spread = 100 * (max(agree_zs) - min(agree_zs)) / np.mean(agree_zs)
    if d["verdict"] == "outlier":
        for a in d["actions"]:
            findings.append(Finding(f"em_crosscheck:{a['solver']}:outlier",
                                    f"{a['solver']} disagrees (Zc {a['zc_err_pct']:+.1f}%, eps_eff {a['eps_err_pct']:+.1f}%): "
                                    f"{a['cause']} ({a['confidence']}). Try: {a['try']}"))
    elif d["verdict"] == "no_majority":
        findings.append(Finding("em_crosscheck:no_majority", f"no agreeing majority: {zs} ohm. {d['actions'][0]['try']}"))
    elif d["verdict"] == "design_off_target":
        findings.append(Finding("em_crosscheck:off_target", f"{d['actions'][0]['why']}. {d['actions'][0]['try']}"))
    if d["loss_note"]:
        findings.append(Finding("em_crosscheck:loss", d["loss_note"], "warning"))
    reference = _em_reference(board, cfg)
    for row in results.values():
        row["vs_reference_pct"] = round(100 * (row["zc_ohm"] - reference["z0_ohm"]) / reference["z0_ohm"], 1)
    backed = [k for k in (d["agreeing"] or []) if abs(results[k]["vs_reference_pct"]) <= REFERENCE_AGREES_PCT]
    if d["agreeing"] and not backed:
        findings.append(Finding("em_crosscheck:reference", f"the agreeing solvers read {d['zc_trusted_ohm']} ohm, and the 2D reference reads "
                                f"{reference['z0_ohm']} ohm. Check the coupon against the board's stackup", "warning"))
    for finding in findings:
        if finding.id.endswith(":outlier"):
            finding.message = finding.message.rstrip(".") + f". The 2D reference reads {reference['z0_ohm']} ohm, which backs {', '.join(backed) or 'neither side'}."
    metrics = {"solvers": results, "spread_pct": round(float(spread), 2), "all_spread_pct": round(float(all_spread), 2),
               "zc_ohm": d["zc_trusted_ohm"],
               "eps_eff": round(float(np.mean([results[k]["eps_eff"] for k in (d["agreeing"] or results)])), 3),
               "at_ghz": f_hz / 1e9, "diagnosis": d, "reference": {**reference, "backs": backed}}
    return Outcome(inputs, metrics, findings, tools)


def _em_reference(board: Board, cfg: dict) -> dict:
    """The coupon's cross-section, solved in 2D from the same stackup. See em_reference.py for what it leaves out."""
    from .em_reference import coplanar_z0
    from .thermal import _stack
    layers, gaps = _stack(board)
    names = [x["name"] for x in layers]
    i, j = sorted((names.index(cfg["signal_layer"]), names.index(cfg["ground_layer"])))
    height_um = 1000 * sum(gaps[i:j]) + sum(x["thickness_um"] for x in layers[i + 1:j])
    return coplanar_z0(float(cfg["width_um"]), float(cfg["gap_um"]), layers[names.index(cfg["signal_layer"])]["thickness_um"],
                       height_um, _dielectric_er(board), float(cfg.get("side_um", 3000)))


def _dielectric_er(board: Board) -> float:
    from .pcbfile import _child, _val
    stackup = _child(_child(board.tree, "setup"), "stackup")
    found = [float(_val(x, "epsilon_r")) for x in stackup if isinstance(x, list) and x and x[0] == "layer" and _val(x, "epsilon_r")]
    return found[0] if found else 4.5


def _interp_logf(table, f):
    pts = sorted((float(a), float(b)) for a, b in table)
    if f <= pts[0][0]:
        return pts[0][1]
    if f >= pts[-1][0]:
        return pts[-1][1]
    for (f0, v0), (f1, v1) in zip(pts, pts[1:]):
        if f0 <= f <= f1:
            return v0 + np.log(f / f0) / np.log(f1 / f0) * (v1 - v0)
    return pts[-1][1]


def friis(stages: list[dict], f_mhz: float) -> dict:
    """Noise figure, gain and output IP3 down a chain, per stage values interpolated in log f.

    OIP3 is None if any active stage doesn't give one: leaving a stage out would report a chain better than it is.
    """
    f_total, g_total, oip3_inv = 1.0, 1.0, 0.0
    oip3_known = True
    for st in stages:
        if "loss_db" in st:
            gain = -_interp_logf(st["loss_db"], f_mhz)
            nf = -gain
            oip3 = st.get("oip3_dbm", 60.0)
        else:
            gain = _interp_logf(st["gain_db"], f_mhz)
            nf = _interp_logf(st["nf_db"], f_mhz)
            oip3_known = oip3_known and "oip3_dbm" in st
            oip3 = _interp_logf(st["oip3_dbm"], f_mhz) if "oip3_dbm" in st else 60.0
        g = 10 ** (gain / 10)
        f_total += (10 ** (nf / 10) - 1) / g_total
        oip3_inv = oip3_inv / g + 1 / (10 ** (oip3 / 10))
        g_total *= g
    return {"gain_db": round(10 * np.log10(g_total), 2), "nf_db": round(10 * np.log10(f_total), 2),
            "oip3_dbm": round(float(-10 * np.log10(oip3_inv)), 2) if oip3_known else None}


def series_groups(chains: list) -> list[list[str]]:
    """Nets in series, one list per RF path. A signal only takes one path, so losses add within a list and not across them."""
    groups: list[list[str]] = []
    leave = None
    for net, entry, out in chains:
        if leave is None or entry[0] != leave:
            groups.append([])
        groups[-1].append(net)
        leave = out[0]
    return groups


def _hop_loss_table(hop_ev) -> list:
    """Loss of the solved hops against frequency in MHz, along the worst path at each frequency."""
    hops = hop_ev.metrics["hops"]
    groups = hop_ev.metrics.get("channels") or [list(hops)]
    freqs = sorted({float(f) for m in hops.values() for f in m["il_by_ghz"]})
    return [[f * 1000, round(max(sum(_nearest_loss(hops[n]["il_by_ghz"], f) for n in g) for g in groups), 4)] for f in freqs]


def _nearest_loss(by_ghz: dict, f: float) -> float:
    key = min(by_ghz, key=lambda k: abs(float(k) - f))
    return by_ghz[key]


@check("cascade", "simulate", needs_board=True)
def cascade(p: Project) -> Outcome:
    """Friis cascade over the band from the stage table, with the measured RF copper added as a stage."""
    cfg = p.section("cascade")
    stages = list(cfg.get("stages") or [])
    if not stages or not cfg.get("freq_mhz"):
        # No table, nothing cascaded. That's a gap to fill, never a clean chain.
        missing = " and ".join(x for x, ok in (("stages", stages), ("freq_mhz", cfg.get("freq_mhz"))) if not ok)
        return Outcome({"stages": _config(p, "stages")}, {}, [Finding("cascade:no_stages",
                       f"cascade has no {missing} in edaloop.yaml, so there is nothing to cascade. Add the stage table from the parts' datasheets")])
    rf = p.ledger.latest().get("rf_path")
    routed = None
    db_per_mm = cfg.get("line_loss_db_per_mm")
    inputs = {"stages": _config(p, "stages")}
    hop_ev = p.ledger.latest().get("em_hops")
    measured = None
    if db_per_mm and hop_ev and hop_ev.status in ("pass", "warn") and current_inputs(p, hop_ev):
        # Solved copper replaces the per-millimetre estimate. Pads and necks are in it, and the parts aren't.
        table = _hop_loss_table(hop_ev)
        stages.insert(0, {"name": "RF copper, solved", "loss_db": table})
        measured = table
        inputs["em_hops_table"] = _config(p, "em_hops_table")
    elif db_per_mm and rf and rf.metrics.get("routed_mm"):
        routed = rf.metrics["routed_mm"]
        stages.insert(0, {"name": "RF copper", "loss_db": [[1, routed * float(db_per_mm)]]})
        inputs.update({k: v for k, v in rf.inputs.items() if k.endswith(".kicad_pcb")})
    per_f = {str(f): friis(stages, float(f)) for f in cfg["freq_mhz"]}
    worst = {"gain_min_db": min(v["gain_db"] for v in per_f.values()),
             "gain_max_db": max(v["gain_db"] for v in per_f.values()),
             "nf_max_db": max(v["nf_db"] for v in per_f.values()),
             "oip3_min_dbm": None if any(v["oip3_dbm"] is None for v in per_f.values()) else min(v["oip3_dbm"] for v in per_f.values())}
    unknown = [st.get("name", "?") for st in stages if "loss_db" not in st and "oip3_dbm" not in st]
    findings = [Finding("cascade:oip3_unknown", f"chain OIP3 isn't computed: no OIP3 given for {', '.join(unknown)}", "warning")] if unknown else []
    return Outcome(inputs, {**worst, "by_freq": per_f, "copper_mm": routed, "copper_source": "solved hops" if measured else
                            ("per-mm estimate" if routed else "stage table only")}, findings)


@check("spice", "simulate", tools=("kicad_cli", "ngspice"))
def spice_benches(p: Project) -> Outcome:
    """DC, transient and noise benches on the schematic's own netlist. Supports group views & build variants."""
    from . import jobset
    from . import pin_map as pin_map_mod

    cfg = p.section("spice")
    if not p.schematic:
        raise RuntimeError("the spice check needs a schematic")
    parts = spice.read_netlist(p.schematic, p.work / "spice_netlist.xml")
    extra = p.root / cfg["registry"] if cfg.get("registry") else None
    registry = spice.load_registry(extra)
    sch_groups = spice.extract_schematic_groups(p.schematic)
    pin_maps = pin_map_mod.merge_pin_maps(
        pin_map_mod.extract_pin_maps(p.schematic),
        pin_map_mod.extract_pin_maps(p.board) if p.board.exists() else None,
    )
    active_variant = str(cfg.get("variant") or p.section("variant").get("active") or "") or None
    variant_defs = jobset.parse_variants(p.schematic) if active_variant else {}

    models = {x.ref: spice.resolve(x, cfg.get("models") or {}, registry) for x in parts}
    findings = [Finding(f"spice:model_missing:{ref}", f"{ref} has no SPICE model and no stated exclusion")
                for ref, m in models.items() if m["kind"] == "missing"]
    metrics: dict = {
        "models": {ref: {"kind": m["kind"], "provenance": m.get("provenance"), "note": m.get("note", "")} for ref, m in models.items()},
        "simulation_coverage": spice.simulation_coverage(sch_groups, cfg.get("benches") or []),
    }
    artifacts = []
    if not findings:
        for bench in cfg["benches"]:
            name = bench["name"]
            view_parts, exclusions = spice.filter_parts_for_view(
                parts, bench=bench, schematic_groups=sch_groups, variant=active_variant, variant_defs=variant_defs,
            )
            deck = spice.build_deck(
                f"{p.name} {name}", view_parts, models, bench,
                spice_cfg=cfg, pin_maps=pin_maps, exclusions=exclusions,
            )
            run = spice.run_deck(deck, p.work / "spice", name)
            metrics[name] = run["values"]
            artifacts.append(str(Path(run["log"]).relative_to(p.root)))
            for measure in run["failed"]:
                findings.append(Finding(f"spice:{name}:{measure}:failed", f"{name}: the measurement {measure} did not resolve"))
    files = [*p.schematic.parent.glob("*.kicad_sch")]
    # Worked out from the models already resolved, so the netlist isn't exported twice. _spice_digest repeats it.
    return Outcome({**_files(p, *files), "spice_config": _spice_models_digest(cfg, models.values()), "variant_config": _config(p, "variant_config")},
                   metrics, findings, {}, artifacts)


@check("hdi", "verify", needs_board=True, version=5)
def hdi_audit(p: Project) -> Outcome:
    """Audit HDI microvia/buried-via rules, differential-pair length/skew/co-layer/via-budget, DRU max gap, and zone priority collisions."""
    from . import hdi
    board = Board(p.board)
    cfg = dict(p.section("hdi"))
    pairs_file = p.root / str(cfg["pairs_file"]) if cfg.get("pairs_file") else None
    if pairs_file is not None:
        cfg["pairs_file"] = str(pairs_file)
    dru_path = p.board.with_suffix(".kicad_dru")
    metrics, raw = hdi.audit(board, cfg, dru_source=dru_path if dru_path.is_file() else None)
    findings = [Finding(fid, msg, sev) for fid, msg, sev in raw]
    return Outcome({**_files(p, p.board, pairs_file, dru_path), "hdi_config": _config(p, "hdi_config")}, metrics, findings)


@check("hsi_integrity", "verify", needs_board=True, version=3)
def hsi_integrity_check(p: Project) -> Outcome:
    """Audit HSI diff pairs and clocks for split-plane crossings, return vias at layer changes, and 3W/5W crosstalk."""
    from . import hdi
    board = Board(p.board)
    cfg = p.section("hdi")
    route_cfg = p.section("route")
    rf_nets = set(_chain_nets(p)) if p.section("rf").get("chains") and (p.root / p.section("rf")["chains"]).exists() else set()
    metrics, raw = hdi.audit_hsi_integrity(board, cfg, route_cfg=route_cfg, rf_nets=rf_nets)
    findings = [Finding(fid, msg, sev) for fid, msg, sev in raw]
    inputs = {
        **_files(p, p.board),
        **_chain_files(p),
        "hdi_config": _config(p, "hdi_config"),
        "route_config": _config(p, "route_config"),
    }
    return Outcome(inputs, metrics, findings)


@check("pin_contracts", "verify", needs_board=True, version=4)
def pin_contracts_check(p: Project) -> Outcome:
    """Verify part pin roles (NC, EN/MODE, supervisor SENSE/MR, balun ports), symbol/IBIS/Datasheets.md contracts, KiCad 11 pin maps, and RF chain continuity."""
    from . import datasheets, pin_contracts
    from . import pin_map as pin_map_mod
    from .scripts.kicad_pcb import load_chains
    board = Board(p.board)
    chains = []
    chains_name = p.section("rf").get("chains")
    if chains_name and (p.root / chains_name).exists():
        chains = load_chains(p.root / chains_name)[0]
    parts_meta = None
    desc_path = p.root / "board_description.yaml"
    if desc_path.exists():
        desc = yaml.safe_load(desc_path.read_text()) or {}
        parts_meta = desc.get("parts")
    cfg = p.section("pin_contracts")
    custom = cfg.get("contracts") if isinstance(cfg, dict) else None
    sym_paths = sorted(p.root.glob("*.kicad_sym"))
    ibis_raw = cfg.get("ibis_files") if isinstance(cfg, dict) else None
    ibis_paths = (
        {k: p.root / v for k, v in ibis_raw.items()} if isinstance(ibis_raw, dict)
        else [p.root / x for x in (ibis_raw or [])]
    )
    ds_sources = []
    if isinstance(cfg, dict):
        if cfg.get("datasheet_dir"):
            ds_sources.append(p.root / str(cfg["datasheet_dir"]))
        for df in cfg.get("datasheet_files") or ():
            ds_sources.append(p.root / str(df))
    ds_specs = datasheets.load_datasheet_specs(ds_sources) if ds_sources else None
    sch_maps = pin_map_mod.extract_pin_maps(p.schematic) if p.schematic and p.schematic.exists() else None
    pcb_maps = pin_map_mod.extract_pin_maps(p.board)
    pin_maps = pin_map_mod.merge_pin_maps(sch_maps, pcb_maps)

    metrics, raw = pin_contracts.audit_pin_contracts(
        board=board, chains=chains, parts_meta=parts_meta, custom_contracts=custom,
        sym_paths=sym_paths, ibis_paths=ibis_paths or None, pin_maps=pin_maps or None,
        datasheet_specs=ds_specs, rails=cfg.get("rails") if isinstance(cfg, dict) else None,
        divider_windows=cfg.get("divider_windows") if isinstance(cfg, dict) else None,
        extra_dividers=cfg.get("dividers") if isinstance(cfg, dict) else None,
    )
    findings = [Finding(fid, msg, sev) for fid, msg, sev in raw]
    ibis_files = list(ibis_paths.values()) if isinstance(ibis_paths, dict) else list(ibis_paths)
    ds_files = [x for src in ds_sources for x in (sorted(src.rglob("*")) if src.is_dir() else [src]) if x.is_file()]
    inputs = {
        **_files(p, p.board, desc_path if desc_path.exists() else None, p.schematic, *sym_paths, *ibis_files, *ds_files),
        **_chain_files(p),
        "pin_contracts_config": _config(p, "pin_contracts_config"),
    }
    return Outcome(inputs, metrics, findings)


@check("pdn", "verify", needs_board=True, version=1)
def pdn_check(p: Project) -> Outcome:
    """Frequency-domain PDN Z(f) vs Z_target analysis with capacitor loop inductance and anti-resonance peaks."""
    from . import pdn
    board = Board(p.board)
    power_cfg = p.section("power")
    pdn_cfg = p.section("pdn")
    parts_meta = None
    desc_path = p.root / "board_description.yaml"
    if desc_path.exists():
        parts_meta = (yaml.safe_load(desc_path.read_text()) or {}).get("parts")
    metrics, raw, arts = pdn.audit_pdn(board, power_cfg, pdn_cfg=pdn_cfg, parts_meta=parts_meta, work=p.work)
    findings = [Finding(fid, msg, sev) for fid, msg, sev in raw]
    inputs = {
        **_files(p, p.board, desc_path if desc_path.exists() else None),
        "power_config": _config(p, "power_config"),
        "pdn_config": _config(p, "pdn_config"),
    }
    artifacts = [str(a.relative_to(p.root)) for a in arts]
    return Outcome(inputs, metrics, findings, artifacts=artifacts)


@check("part_lifecycle", "verify", needs_board=False, version=2)
def part_lifecycle_check(p: Project) -> Outcome:
    """Audit component lifecycle status against `.kicad_dbl`, `Datasheets.md`, or KiCAD-Prism catalog manifests."""
    from . import datasheets

    cfg = p.section("part_lifecycle")
    desc_path = p.root / "board_description.yaml"
    parts_list: list[dict] = []
    if desc_path.exists():
        desc = yaml.safe_load(desc_path.read_text()) or {}
        for ref, meta in sorted((desc.get("parts") or {}).items()):
            parts_list.append({"ref": ref, **(meta or {})})
    elif p.board.exists():
        from .pcbfile import _children, _val
        b = Board(p.board)
        for fp in b.tree:
            if not (isinstance(fp, list) and fp and fp[0] == "footprint"):
                continue
            ref = str(_val(fp, "fp_text", "?"))
            val = ""
            mpn = ""
            sheet = ""
            for pr in _children(fp, "property"):
                if len(pr) >= 3:
                    if pr[1] == "Reference":
                        ref = str(pr[2])
                    elif pr[1] == "Value":
                        val = str(pr[2])
                    elif pr[1] == "MPN":
                        mpn = str(pr[2])
                    elif pr[1] == "Datasheet":
                        sheet = str(pr[2])
            parts_list.append({"ref": ref, "value": val, "mpn": mpn, "datasheet": sheet})

    catalog: list[dict] = []
    extra_files: list[Path] = []
    for rel in cfg.get("dbl_files") or ():
        fp = p.root / str(rel)
        extra_files.append(fp)
        catalog.extend(datasheets.load_kicad_dbl(fp))
    for rel in cfg.get("prism_manifests") or ():
        fp = p.root / str(rel)
        extra_files.append(fp)
        if fp.exists():
            catalog.extend(datasheets.parse_prism_catalog_payload(json.loads(fp.read_text(errors="replace"))))
    ds_sources = [p.root / str(x) for x in (cfg.get("datasheet_paths") or ())]
    ds_specs = datasheets.load_datasheet_specs(ds_sources) if ds_sources else {}
    for s in ds_sources:
        if s.is_dir():
            extra_files.extend(sorted(f for f in s.rglob("*") if f.is_file()))
        else:
            extra_files.append(s)

    metrics, raw = datasheets.audit_part_lifecycle(
        parts_list,
        catalog=catalog or None,
        datasheet_specs=ds_specs or None,
        require_released=bool(cfg.get("require_released", False)),
        access_cfg={k: cfg.get(k) for k in ("nda_severity", "flag_registration", "require_datasheet") if k in cfg},
    )
    findings = [Finding(fid, msg, sev) for fid, msg, sev in raw]
    inputs = {
        **_files(p, desc_path if desc_path.exists() else None, p.board if p.board.exists() else None, *extra_files),
        "part_lifecycle_config": _config(p, "part_lifecycle_config"),
    }
    return Outcome(inputs, metrics, findings)


@check("copper_hygiene", "verify", needs_board=True, version=2)
def copper_hygiene_check(p: Project) -> Outcome:
    """Audit copper slivers, multi-spoke power fanouts, parallel redundant traces, and F.Cu-only switch-node copper hygiene."""
    from . import copper_hygiene
    drc_path = p.work / "drc.json"
    drc_report = None
    if drc_path.exists():
        try:
            drc_report = json.loads(drc_path.read_text())
        except ValueError:
            drc_report = None
    metrics, raw = copper_hygiene.audit(Board(p.board), p.section("copper_hygiene"), drc_report=drc_report)
    findings = [Finding(fid, msg, sev) for fid, msg, sev in raw]
    return Outcome({**_files(p, p.board, drc_path), "copper_hygiene_config": _config(p, "copper_hygiene_config")}, metrics, findings)


@check("route_geometry", "verify", needs_board=True, version=1)
def route_geometry_check(p: Project) -> Outcome:
    """Audit routed tracks for octilinear angles, sawtooth bursts, 0.025 mm grid alignment, and axial pad exits."""
    from . import layout_contracts
    metrics, raw = layout_contracts.audit_route_geometry(Board(p.board), p.section("route_geometry"))
    findings = [Finding(fid, msg, sev) for fid, msg, sev in raw]
    return Outcome({**_files(p, p.board), "route_geometry_config": _config(p, "route_geometry_config")}, metrics, findings)


@check("net_hygiene", "verify", needs_board=True, version=1)
def net_hygiene_check(p: Project) -> Outcome:
    """Find single-pin nets from the board's pads, before KiCad's ERC is reached; pins a contract lets float are named so."""
    from . import net_hygiene
    metrics, raw = net_hygiene.audit(Board(p.board), p.section("net_hygiene"))
    findings = [Finding(fid, msg, sev) for fid, msg, sev in raw]
    return Outcome({**_files(p, p.board), "net_hygiene_config": _config(p, "net_hygiene_config")}, metrics, findings)


@check("retention", "verify", needs_board=True, version=1)
def retention_check(p: Project) -> Outcome:
    """Plug-in modules (SOM, mezzanine, M.2) have standoff holes where the maker's drawing puts them, with the right drill and keepout."""
    from . import retention
    metrics, raw = retention.audit(Board(p.board), p.section("mechanical"))
    findings = [Finding(fid, msg, sev) for fid, msg, sev in raw]
    return Outcome({**_files(p, p.board), "retention_config": _config(p, "retention_config")}, metrics, findings)


@check("isolation", "verify", needs_board=True, version=1)
def isolation_check(p: Project) -> Outcome:
    """Isolation barriers: the stated copper gap between two groups of nets on every layer, and the moat corridor kept clear."""
    from . import isolation
    metrics, raw = isolation.audit(Board(p.board), p.section("isolation"))
    findings = [Finding(fid, msg, sev) for fid, msg, sev in raw]
    return Outcome({**_files(p, p.board), "isolation_config": _config(p, "isolation_config")}, metrics, findings)


@check("symbolic", "verify", needs_board=False, version=1)
def symbolic_check(p: Project) -> Outcome:
    """Evaluate symbolic MNA transfer-function specs (DC gain, LHP stability, -3 dB bandwidth)."""
    from . import symbolic

    cfg = p.section("symbolic")
    benches = list(cfg.get("benches") or ())
    metrics, raw = symbolic.audit_symbolic_benches(benches)
    findings = [Finding(fid, msg, sev) for fid, msg, sev in raw]
    return Outcome({"symbolic_config": _config(p, "symbolic_config")}, metrics, findings)


@check("doc_hygiene", "verify", needs_board=True, version=1)
def doc_hygiene_check(p: Project) -> Outcome:
    """Enforce component documentation hygiene: MPN/Datasheet metadata, stand-in flags, and labeled testpoints."""
    from .pcbfile import _children, _val

    cfg = p.section("doc_hygiene")
    require_mpn = bool(cfg.get("require_mpn", False))
    require_ds = bool(cfg.get("require_datasheet", False))
    b = Board(p.board)
    findings: list[Finding] = []
    checked = 0
    assumed = 0
    for fp in b.tree:
        if not (isinstance(fp, list) and fp and fp[0] == "footprint"):
            continue
        checked += 1
        props: dict[str, str] = {}
        for pr in _children(fp, "property"):
            if len(pr) >= 3:
                props[str(pr[1])] = str(pr[2])
        ref = props.get("Reference") or str(_val(fp, "fp_text", "?"))
        descr = str(_val(fp, "descr", ""))
        if "ASSUMED" in descr.upper() or "edaloop stand-in" in descr:
            assumed += 1
            findings.append(Finding(f"doc_hygiene:assumed:{ref}", f"{ref}: uses ASSUMED stand-in footprint geometry", "warning"))
        if require_mpn and not ref.startswith(("J", "H", "MH", "FID", "TP")) and not props.get("MPN"):
            findings.append(Finding(f"doc_hygiene:missing_mpn:{ref}", f"{ref}: missing MPN field"))
        if require_ds and not ref.startswith(("R", "C", "H", "MH", "FID", "TP")) and not props.get("Datasheet"):
            findings.append(Finding(f"doc_hygiene:missing_datasheet:{ref}", f"{ref}: missing Datasheet URL/path", "warning"))
        if re.match(r"^(?:TP|PROBE)\d*$", ref, re.I) and not props.get("Value"):
            findings.append(Finding(f"doc_hygiene:unlabeled_tp:{ref}", f"{ref}: test point has blank Value/label", "warning"))
    inputs = {**_files(p, p.board, p.schematic), "doc_hygiene_config": _config(p, "doc_hygiene_config")}
    return Outcome(inputs, {"footprints_checked": checked, "stand_in_count": assumed, "finding_count": len(findings)}, findings)


@check("dft", "verify", needs_board=True, version=1)
def dft_check(p: Project) -> Outcome:
    """Automated Design-for-Test audit: pogo coverage on rails, probe pitch, pad size, and tall-part clearance."""
    from . import mechanical

    cfg = p.section("dft")
    mech_cfg = p.section("mechanical")
    power_cfg = p.section("power")
    step_dirs = [p.root / str(d) for d in (cfg.get("step_dirs") or mech_cfg.get("step_dirs") or ())]
    rig_path = p.work / "test_rig.json"
    rig_kwargs = {
        "rails": power_cfg.get("rails") or [],
        "required_nets": cfg.get("required_nets") or [],
        "min_pitch_mm": float(cfg.get("min_pitch_mm", 1.9)),
        "min_pad_mm": float(cfg.get("min_pad_mm", 0.8)),
        "tall_height_mm": float(cfg.get("tall_height_mm", 5.0)),
        "tall_clearance_mm": float(cfg.get("tall_clearance_mm", 2.5)),
        "heights": mech_cfg.get("part_height_mm") or {},
        "step_dirs": step_dirs or None,
    }
    mechanical.export_test_rig_manifest(p.board, rig_path, **rig_kwargs)
    metrics, raw = mechanical.audit_dft(p.board, **rig_kwargs)
    findings = [Finding(fid, msg, sev) for fid, msg, sev in raw]
    step_files = [f for d in step_dirs if d.exists() for f in sorted(d.glob("*.st*p"))]
    inputs = {
        **_files(p, p.board, *step_files),
        "power_config": _config(p, "power_config"),
        "dft_config": _config(p, "dft_config"),
    }
    return Outcome(inputs, metrics, findings, artifacts=[str(rig_path.relative_to(p.root))] if rig_path.exists() else [])


@check("rigid_flex", "verify", needs_board=True, version=1)
def rigid_flex_check(p: Project) -> Outcome:
    """Verify IPC-2223 bend radii, bend-zone via/pad exclusion, perpendicular crossings, and trace staggering."""
    from . import rigid_flex

    cfg = p.section("rigid_flex")
    zones = rigid_flex.parse_bend_zones(p.board, cfg.get("bend_zones"))
    metrics, raw = rigid_flex.audit_rigid_flex(
        p.board,
        zones,
        max_angle_deviation_deg=float(cfg.get("max_angle_deviation_deg", 15.0)),
    )
    findings = [Finding(fid, msg, sev) for fid, msg, sev in raw]
    inputs = {**_files(p, p.board), "rigid_flex_config": _config(p, "rigid_flex_config")}
    return Outcome(inputs, metrics, findings)


# ---------------------------------------------------------------- evaluate

def _lookup(metrics: dict, dotted: str):
    v = metrics
    for part in dotted.split("."):
        if not isinstance(v, dict) or part not in v:
            return None
        v = v[part]
    return v


def _spice_digest(p: Project) -> str:
    cfg = p.section("spice")
    extra = p.root / cfg["registry"] if cfg.get("registry") else None
    parts = spice.read_netlist(p.schematic, p.work / "spice_netlist.xml")
    reg = spice.load_registry(extra)
    return _spice_models_digest(cfg, [spice.resolve(x, cfg.get("models") or {}, reg) for x in parts])


def _spice_models_digest(cfg: dict, models) -> str:
    files = sorted({m["file"] for m in models if m.get("file")})
    return _digest([cfg, [sha_file(Path(f)) for f in files]])


def _hop_table_digest(p: Project) -> str | None:
    hop = p.ledger.latest().get("em_hops")
    return _digest(_hop_loss_table(hop)) if hop else None


def _requirement_checks(p: Project) -> set[str]:
    return {req["metric"].split(".", 1)[0] for req in p.cfg.get("requirements") or []} - {"requirements"}


def _requirements_digest(p: Project) -> str:
    latest = p.ledger.latest()
    # The evidence's own content, not only its time: two runs can land in the same second.
    read = {name: [latest[name].when, latest[name].status, latest[name].metrics] for name in _requirement_checks(p) if name in latest}
    return _digest([p.cfg.get("requirements"), read])


# Every input that isn't a file, and how to work out its digest again now. A check records a key through
# _config, and current_inputs recomputes it from here, so the two can't drift apart. A key missing from
# this table makes evidence stale, and a key that can no longer be worked out does too.
CONFIG_DIGESTS = {
    "drc_config": lambda p: _digest(p.section("drc")),
    "rf_config": lambda p: _digest(p.section("rf")),
    "route_config": lambda p: _digest(p.section("route")),
    "rf_layout_config": lambda p: _digest(p.section("rf_layout")),
    "placement_config": lambda p: _digest(p.section("placement")),
    "power_config": lambda p: _digest(p.section("power")),
    "thermal_config": lambda p: _digest([p.section("thermal"), p.section("power")]),
    "em_config": lambda p: _digest(p.section("em")),
    "em_fast_config": lambda p: _digest([{k: p.section("em").get(k) for k in _GEOMETRY_KEYS},
                                         p.section("em").get("fast") or {"solver": "emerge", "quality": "Draft", "adaptive_mesh": 4}]),
    "em_hops_config": lambda p: _digest([p.section("em_hops"), p.section("em_hops").get("solver") or {"solver": "emerge", "quality": "Accurate"}]),
    "em_hops_fast_config": lambda p: _digest([p.section("em_hops"), p.section("route").get("reference_layers")]),
    "em_hops_table": _hop_table_digest,
    "stackup": lambda p: Board(p.board).stackup_digest(),
    "stages": lambda p: _digest(p.section("cascade")),
    "rule_profile": _rule_digest,
    "spice_config": _spice_digest,
    "hdi_config": lambda p: _digest(p.section("hdi")),
    "hsi_integrity_config": lambda p: _digest([p.section("hdi"), p.section("route")]),
    "pin_contracts_config": lambda p: _digest(p.section("pin_contracts")),
    "pdn_config": lambda p: _digest(p.section("pdn")),
    "part_lifecycle_config": lambda p: _digest(p.section("part_lifecycle")),
    "symbolic_config": lambda p: _digest(p.section("symbolic")),
    "copper_hygiene_config": lambda p: _digest(p.section("copper_hygiene")),
    "route_geometry_config": lambda p: _digest(p.section("route_geometry")),
    "net_hygiene_config": lambda p: _digest(p.section("net_hygiene")),
    "retention_config": lambda p: _digest(p.section("mechanical").get("modules")),
    "isolation_config": lambda p: _digest(p.section("isolation")),
    "doc_hygiene_config": lambda p: _digest(p.section("doc_hygiene")),
    "dft_config": lambda p: _digest([p.section("dft"), p.section("mechanical")]),
    "rigid_flex_config": lambda p: _digest(p.section("rigid_flex")),
    "variant_config": lambda p: _digest([p.section("variant"), p.section("spice").get("variant")]),
    "requirements": _requirements_digest,
}


def _config(p: Project, key: str) -> str:
    return CONFIG_DIGESTS[key](p)


def current_inputs(p: Project, ev: Evidence) -> bool:
    """True while every input the evidence read still has the same content, and the same logic and tools would produce it."""
    if ev.check in REGISTRY:
        try:
            expected = check_identity(ev.check)
        except Exception:  # noqa: BLE001 - a toolchain that can't be read now can't vouch for the old result
            return False
        # Evidence from before identities were recorded has none, so it's stale too: nothing says which logic wrote it.
        if any(ev.inputs.get(k) != v for k, v in expected.items()):
            return False
    for key, digest in ev.inputs.items():
        if key.startswith("@"):
            continue
        if key in CONFIG_DIGESTS:
            try:
                if _config(p, key) != digest:
                    return False
            except Exception:  # noqa: BLE001 - an input that can't be read now can't vouch for the old result
                return False
            # A requirement's verdict is only as fresh as the evidence it was read from.
            if key == "requirements":
                latest = p.ledger.latest()
                if any(name in latest and not current_inputs(p, latest[name]) for name in _requirement_checks(p)):
                    return False
            continue
        path = p.root / key
        if path.exists():
            if sha_file(path) != digest:
                return False
        elif digest != ABSENT:
            return False
    return True


def requirement_message(req: dict, value) -> str:
    """A missed requirement's finding text. A waiver bound to a reading quotes it, so it's built in one place."""
    return f"{req['id']}: {req['metric']} = {value}, limit [{req.get('min')}, {req.get('max')}]"


@check("requirements", "evaluate")
def requirements(p: Project) -> Outcome:
    """Every stated requirement traced to one metric on fresh evidence. Stale evidence fails the requirement."""
    latest = p.ledger.latest()
    findings, rows = [], []
    for req in p.cfg.get("requirements") or []:
        check_name, metric = req["metric"].split(".", 1)
        ev = latest.get(check_name)
        row = {"id": req["id"], "text": req.get("text", ""), "metric": req["metric"],
               "min": req.get("min"), "max": req.get("max"), "value": None, "state": "no evidence"}
        rows.append(row)
        if ev is None:
            findings.append(Finding(f"requirements:{req['id']}", f"{req['id']}: {check_name} has not run"))
            continue
        if not current_inputs(p, ev):
            row["state"] = "stale"
            findings.append(Finding(f"requirements:{req['id']}", f"{req['id']}: {check_name} evidence is stale"))
            continue
        value = _lookup(ev.metrics, metric)
        row["value"] = value
        if value is None:
            findings.append(Finding(f"requirements:{req['id']}", f"{req['id']}: {req['metric']} was not measured"))
            row["state"] = "not measured"
            continue
        low = req.get("min")
        high = req.get("max")
        ok = (low is None or value >= low) and (high is None or value <= high)
        row["state"] = "met" if ok else "missed"
        if not ok:
            findings.append(Finding(f"requirements:{req['id']}", requirement_message(req, value)))
    inputs = {"requirements": _config(p, "requirements"), **_files(p, p.cfg_path)}
    return Outcome(inputs, {"rows": rows, "met": sum(r["state"] == "met" for r in rows), "total": len(rows)}, findings)


# ---------------------------------------------------------------- release

def withdrawn_waivers(p: Project, ev: Evidence) -> list[dict]:
    """Findings this evidence counted as waived, whose waiver is no longer in the project, or has lapsed. The result can't stand without it."""
    waivers = p.waivers()
    return [f for f in ev.findings if f.get("waived_by") and not any(w.applies(f["id"], f["message"]) for w in waivers)]


def gate_state(p: Project) -> list[dict]:
    """The state of every check the project's gate requires, with staleness resolved now."""
    latest = p.ledger.latest()
    if not p.gate():
        # Nothing gated is not the same as everything passing.
        return [{"check": "gate", "stage": "release", "state": "empty", "when": "",
                 "summary": "edaloop.yaml gates no checks, so no evidence stands behind a release. A person decides what the gate holds"}]
    rows = []
    for name in p.gate():
        ev = latest.get(name)
        if name not in REGISTRY:
            rows.append({"check": name, "stage": "?", "state": "unknown", "when": "",
                         "summary": f"{name} is gated in edaloop.yaml but no check has that name. See list_checks"})
            continue
        if ev is None:
            state = "missing"
        elif not current_inputs(p, ev) or withdrawn_waivers(p, ev):
            state = "stale"
        else:
            state = ev.status
        summary = ev.summary if ev else ""
        if ev and withdrawn_waivers(p, ev):
            summary = f"{summary}. It relied on a waiver that is no longer in edaloop.yaml"
        rows.append({"check": name, "stage": REGISTRY[name]["stage"], "state": state, "summary": summary, "when": ev.when if ev else ""})
    return rows


def fab_notes(p: Project) -> str:
    """The callout a fabricator needs to hold 50 ohm. A width only means something on the stackup it was solved for."""
    bench = {}
    described = p.root / "board_description.yaml"
    if described.exists():
        bench = yaml.safe_load(described.read_text())
    stack = bench.get("stackup") or {}
    copper = Board(p.board).copper_thickness_um()
    reference = (p.section("route").get("reference_layers") or ["In1.Cu"])[0]
    lines = [f"Fabrication notes for {p.name}", "", "Copper, um: " + ", ".join(f"{k} {v:g}" for k, v in copper.items())]
    if stack:
        lines.append("Dielectric, mm, top to bottom: " + ", ".join(f"{x:g}" for x in stack.get("dielectric_mm", [])))
        lines.append(f"Relative permittivity: {stack.get('epsilon_r')}, loss tangent {stack.get('loss_tangent')}")
    if bench.get("rf_line_width_mm"):
        gap = (bench.get("layout") or {}).get("pour_clearance_mm", 0.3)
        lines.append(f"Controlled impedance: 50 ohm CPWG on F.Cu, {bench['rf_line_width_mm']} mm trace, {gap} mm gap, referenced to {reference}.")
    lines += ["Confirm this stackup before fabrication, or give the fabricator's own, so that the width can be solved again.", ""]
    return "\n".join(lines)


def review_pack(p: Project) -> dict:
    """Everything a person needs to review the design, whatever the gate says. It holds no Gerbers, so it can't be sent to a fab by mistake."""
    cli = toolchain.paths()["kicad_cli"]
    out = p.root / "review"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir()
    steps = [[cli, "pcb", "render", "--quality", "basic", "--width", "1800", "--height", "1800", "--side", "top", "-o", out / "board_top.png", p.board],
             [cli, "pcb", "render", "--quality", "basic", "--width", "1800", "--height", "1800", "--side", "bottom", "-o", out / "board_bottom.png", p.board],
             [cli, "pcb", "export", "pdf", "--layers", "F.Cu,F.SilkS,Edge.Cuts", "--mode-single", "-o", out / "board_front.pdf", p.board],
             [cli, "pcb", "export", "pos", "--format", "csv", "--units", "mm", "-o", out / "positions.csv", p.board]]
    if p.schematic:
        steps += [[cli, "sch", "export", "pdf", "-o", out / "schematic.pdf", p.schematic],
                  [cli, "sch", "export", "bom", "-o", out / "bom.csv", p.schematic]]
    failed = []
    for cmd in steps:
        r = toolchain.run(cmd, timeout=600)
        if r.returncode != 0:
            failed.append(f"{cmd[1]} {cmd[2]}: {r.stderr.strip()[-200:]}")
    (out / "fab_notes.txt").write_text(fab_notes(p))
    try:
        from . import docs_lab, jobset
        rf_nets = set(_chain_nets(p)) if p.section("rf").get("chains") and (p.root / p.section("rf")["chains"]).exists() else set()
        pwr_nets = {str(r.get("net")) for r in (p.section("power").get("rails") or []) if r.get("net")}
        docs_lab.generate_docs_lab(
            p.board,
            out / "docs_lab",
            rf_nets=rf_nets,
            clock_nets=set(p.section("route").get("hsi_clocks") or ()),
            power_nets=pwr_nets,
            heights=p.section("mechanical").get("part_height_mm") or {},
        )
        jobset.write_jobset(out / f"{p.name}.kicad_jobset", p.name)
    except Exception:  # noqa: BLE001 - optional supplemental docs shouldn't mask missing-kicad review exports
        pass
    rows = gate_state(p)
    blockers = [{"check": r["check"], "state": r["state"], "summary": r["summary"]} for r in rows if r["state"] not in ("pass", "warn")]
    warnings = [{"check": r["check"], "summary": r["summary"]} for r in rows if r["state"] == "warn"]
    (out / "status.json").write_text(json.dumps({"name": p.name, "board_sha256": sha_file(p.board), "ready_to_release": not blockers,
                                                 "blockers": blockers, "warnings": warnings, "export_failures": failed}, indent=1))
    return {"folder": str(out.relative_to(p.root)), "files": sorted(x.name for x in out.iterdir()), "ready_to_release": not blockers,
            "blockers": [b["check"] for b in blockers], "export_failures": failed}


def _release_inputs(p, rows):
    latest = p.ledger.latest()
    evidence = {r["check"]: asdict(latest[r["check"]]) for r in rows if r["check"] in latest}
    artifacts = [p.root / a for ev in evidence.values() for a in ev["artifacts"]]
    if any(not a.is_file() for a in artifacts):
        raise ValueError("Missing gate evidence artifact")
    reviews = [p.root / path for path in p.section("release_evidence").values()]
    files = _files(p, p.cfg_path, p.board, p.project_file, p.board.with_suffix(".kicad_dru"),
                   p.schematic, rf_baseline_path(p), *artifacts, *reviews)
    if any(key.endswith(".kicad_sch") and value == ABSENT for key, value in files.items()):
        raise ValueError("Missing schematic sheet")
    return {"files": files, "stackup": Board(p.board).stackup_digest(), "kicad_cli": tool_identity("kicad_cli"),
            "evidence": evidence, "waivers": [w.__dict__ for w in p.waivers()]}


def _blocked(reason):
    return {"released": False, "blockers": [{"check": "export", "state": "error", "summary": reason}]}


def release(p: Project) -> dict:
    """Keep the last complete package until a new export passes all checks."""
    from tempfile import TemporaryDirectory

    rows = gate_state(p)
    blockers = [r for r in rows if r["state"] not in ("pass", "warn")]
    if blockers:
        return {"released": False, "blockers": blockers}
    try:
        with TemporaryDirectory(dir=p.root) as tmp:
            return _stage_release(p, rows, Path(tmp))
    except (OSError, ValueError) as exc:
        return _blocked(str(exc))


def _stage_release(p, rows, stage):
    inputs = _release_inputs(p, rows)
    board_sha = inputs["files"][str(p.board.relative_to(p.root))]
    scope = p.cfg.get("release_scope", "unspecified")
    required = p.section("release_evidence")
    if scope not in ("production", "quotation", "unspecified"):
        return _blocked("Unknown release scope")
    if scope == "production" and not {"review", "mechanical", "electrical"} <= required.keys():
        return _blocked("Production requires review, mechanical and electrical evidence")
    for role, path in required.items():
        proof = json.loads((p.root / path).read_text())
        if (not isinstance(proof, dict) or proof.get("board_sha256") != board_sha
                or proof.get("role") != role or proof.get("status") != "pass" or not proof.get("reviewer")):
            return _blocked(f"Missing or stale {role} approval")
    from .export import clean_gerber_dir

    out = stage / "release"
    cli = toolchain.paths()["kicad_cli"]
    (out / "gerbers").mkdir(parents=True, exist_ok=True)
    clean_gerber_dir(out / "gerbers")
    steps = [
        [cli, "pcb", "export", "gerbers", "-o", f"{out}/gerbers/", p.board],
        [cli, "pcb", "export", "drill", "-o", f"{out}/gerbers/", p.board],
        [cli, "pcb", "export", "pos", "--format", "csv", "--units", "mm", "-o", out / "positions.csv", p.board],
    ]
    if p.schematic:
        steps.append([cli, "sch", "export", "bom", "-o", out / "bom.csv", p.schematic])
        steps.append([cli, "sch", "export", "pdf", "-o", out / "schematic.pdf", p.schematic])
    missing = []
    for cmd in steps:
        before = set(out.rglob("*"))
        try:
            r = toolchain.run(cmd, timeout=600)
        except (OSError, subprocess.SubprocessError) as e:
            # An exporter that can't start is an error, and it mustn't leave a half-written release folder behind.
            return {"released": False, "blockers": [{"check": "export", "state": "error", "summary": f"{type(e).__name__}: {e}"[:300]}]}
        if r.returncode != 0:
            return {"released": False, "blockers": [{"check": "export", "state": "error", "summary": r.stderr.strip()[-300:]}]}
        created = [f for f in set(out.rglob("*")) - before if f.is_file() and f.stat().st_size]
        target = Path(cmd[cmd.index("-o") + 1])
        if target.is_dir():
            pattern = r"\.(?:drl|xln)" if cmd[3] == "drill" else r"\.g(?:br|[tb][a-z]|[0-9]+|m[0-9]+)"
            valid = any(f.parent == target and re.fullmatch(pattern, f.suffix.lower()) for f in created)
        else:
            valid = target in created
        if not valid:
            missing.append(cmd[3])
    if _release_inputs(p, rows) != inputs or any(r["state"] not in ("pass", "warn") for r in gate_state(p)):
        return {"released": False, "blockers": [{"check": "export", "state": "stale",
                                                 "summary": "the board or the evidence changed while the files were exported, so they may not match. Run release again"}]}
    if missing:
        return _blocked("Missing or empty export: " + ", ".join(missing))
    if len(inputs["evidence"]) != len(rows):
        return _blocked("Missing gate evidence")
    baseline = rf_baseline_path(p)
    manifest = {**inputs, "name": p.name, "board_sha256": board_sha,
                "rf_baseline_sha256": sha_file(baseline) if baseline.exists() else None,
                "scope": p.cfg.get("release_scope", "unspecified"), "gate": rows,
                "ungated": sorted(set(REGISTRY) - set(inputs["evidence"])),
                "outputs": {str(f.relative_to(out)): sha_file(f) for f in out.rglob("*") if f.is_file()}}
    (out / "MANIFEST.json").write_text(json.dumps(manifest, indent=1, default=str))
    archive = stage / f"{p.name}_release.zip"
    if archive.parent != stage:
        return _blocked("Invalid archive name")
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(out.rglob("*")):
            if f.is_file():
                z.write(f, f.relative_to(out))
    if _release_inputs(p, rows) != inputs or gate_state(p) != rows:
        return _blocked("Release inputs changed during packaging")
    previous = stage / "previous"
    target = p.root / "release"
    if target.exists():
        target.rename(previous)
    try:
        out.rename(target)
        archive.replace(p.root / archive.name)
    except OSError:
        if target.exists():
            target.rename(out)
        if previous.exists():
            previous.rename(target)
        raise
    return {"released": True, "archive": archive.name, "board_sha256": board_sha,
            "warnings": [r["check"] for r in rows if r["state"] == "warn"]}

def verify_release(p: Project) -> dict:
    """Compare both published copies to each other, the live project and the current gate."""
    out = p.root / "release"
    try:
        rows = gate_state(p)
        if any(row["state"] not in ("pass", "warn") for row in rows):
            return {"valid": False, "reason": "Gate is no longer satisfied"}
        data = json.loads((out / "MANIFEST.json").read_text())
        inputs = _release_inputs(p, rows)
        if (data["gate"] != rows or data["board_sha256"] != sha_file(p.board)
                or data["scope"] != p.cfg.get("release_scope", "unspecified")
                or any(_digest(data[key]) != _digest(value) for key, value in inputs.items())):
            return {"valid": False, "reason": "Release inputs changed"}
        files = {str(f.relative_to(out)): sha_file(f) for f in out.rglob("*") if f.is_file()}
        with zipfile.ZipFile(p.root / f"{p.name}_release.zip") as z:
            if (len(z.namelist()) != len(files) or set(z.namelist()) != set(files)
                    or any(sha_bytes(z.read(k)) != v for k, v in files.items())):
                return {"valid": False, "reason": "Archive differs from release directory"}
        del files["MANIFEST.json"]
        if not files or files != data["outputs"]:
            return {"valid": False, "reason": "Export hashes changed"}
        return {"valid": True, "scope": data["scope"], "outputs": len(files)}
    except (OSError, KeyError, TypeError, ValueError, zipfile.BadZipFile) as exc:
        return {"valid": False, "reason": str(exc)}
