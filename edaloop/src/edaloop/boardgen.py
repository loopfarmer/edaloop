"""A KiCad project from a written board description: schematic, placement, pours and edaloop.yaml.

The description in testbenches/ states the netlist and how the parts sit on the RF line. Positions are solved
from the parts' own courtyards, in kicad_ops.py, so a changed part re-solves the board instead of invalidating a
table. Routing is `edaloop route --by-class`, as for any other board. Generated files are never hand-edited:
change the description and build again.
"""
from __future__ import annotations

import functools
import json
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import yaml

from . import rf_rules, toolchain
from . import schematic as drawing
from .project import ProjectError

OPS = Path(__file__).with_name("kicad_ops.py")
STANDARD_LIBS = ["/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints", "/usr/share/kicad/footprints",
                 "/usr/share/kicad-nightly/footprints"]


def standard_libs() -> list[str]:
    """KiCad's own footprint libraries: first those installed with the kicad-cli edaloop is set up with, so a board built
    for KiCad 11 takes KiCad 11's footprints where KiCad 10 is installed too, then the usual places."""
    found = shutil.which(toolchain.paths()["kicad_cli"])
    near = []
    if found:
        root = Path(found).resolve().parent.parent      # KiCad.app/Contents, or /usr
        near = [root / "SharedSupport" / "footprints", root / "share" / "kicad" / "footprints",
                root / "share" / "kicad-nightly" / "footprints"]
        if Path(found).resolve().name == "kicad-docker":
            near.append(_docker_footprints(str(Path(found).resolve())))
    out = []
    for d in [*(str(p) for p in near if p and p.is_dir()), *STANDARD_LIBS]:
        if d not in out:
            out.append(d)
    return out
@functools.lru_cache(maxsize=None)
def _docker_footprints(wrapper: str) -> Path | None:
    """The footprint libraries inside KiCad's Docker image, which tools/kicad-docker copies out to a cache. None if it can't."""
    try:
        done = subprocess.run([wrapper, "--edaloop-footprints"], capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = done.stdout.strip().splitlines()
    return Path(lines[-1]) if done.returncode == 0 and lines else None


def _kicad_footprint_var() -> str:
    """KiCad's standard footprint-library environment variable (e.g. KICAD10_FOOTPRINT_DIR or KICAD11_FOOTPRINT_DIR)."""
    found = shutil.which(toolchain.paths()["kicad_cli"])
    if found:
        root = Path(found).resolve().parent.parent
        for rel in ("SharedSupport/template/fp-lib-table", "share/kicad/template/fp-lib-table",
                    "share/kicad-nightly/template/fp-lib-table"):
            tpl = root / rel
            if tpl.is_file():
                m = re.search(r"\$\{(KICAD\d+_FOOTPRINT_DIR)\}", tpl.read_text(errors="replace"))
                if m:
                    return m.group(1)
    return f"KICAD{toolchain.kicad_major()}_FOOTPRINT_DIR"


# Stand-ins for the shipped testbenches' own land patterns, so they build with nothing fetched. Searched after any folder the
# caller names, so a real library of the same name wins. data/footprints/README.md says what each one is and what it assumes.
BUNDLED_FOOTPRINTS = Path(__file__).with_name("data") / "footprints"
STAND_IN = "edaloop stand-in"     # how a bundled footprint's descr begins, and what the project_files check looks for on a board


def stand_ins(bench: dict, libs_from: dict[str, Path]) -> list[dict]:
    """The parts placed from a bundled stand-in, each marked when its package is a guess rather than a copy of the maker's part."""
    out = []
    for ref, footprint in sorted((bench.get("layout") or {}).get("footprints", {}).items()):
        lib, _, name = footprint.partition(":")
        if libs_from.get(lib) != BUNDLED_FOOTPRINTS:
            continue
        path = BUNDLED_FOOTPRINTS / f"{lib}.pretty" / f"{name}.kicad_mod"
        text = path.read_text() if path.exists() else ""
        out.append({"ref": ref, "footprint": footprint, "assumed": "ASSUMED" in text})
    return out


def unresolved_footprints(bench: dict, footprint_dirs: list[Path]) -> list[dict]:
    """Each part whose footprint the placer couldn't load, as {ref, footprint, why}. `why` is `none` (no footprint named),
    `no_library` (no `library:` prefix), `no_such_library` (no such .pretty in any folder searched) or `not_in_library`.
    Searched as the placer searches: the --footprints folders, edaloop's stand-ins, then KiCad's own libraries."""
    roots = [Path(x) for x in [*footprint_dirs, BUNDLED_FOOTPRINTS, *standard_libs()]]
    given = (bench.get("layout") or {}).get("footprints") or {}
    out = []
    for ref in sorted(bench.get("parts") or {}, key=lambda r: (re.sub(r"\d", "", r), int(re.sub(r"\D", "", r) or 0), r)):
        footprint = str(given.get(ref) or "")
        lib, sep, name = footprint.partition(":")
        if not footprint:
            why = "none"
        elif not sep or not lib or not name:
            why = "no_library"
        else:
            libs = [r / f"{lib}.pretty" for r in roots if (r / f"{lib}.pretty").is_dir()]
            why = "no_such_library" if not libs else None if any((x / f"{name}.kicad_mod").is_file() for x in libs) else "not_in_library"
        if why:
            out.append({"ref": ref, "footprint": footprint, "why": why})
    return out


_WHY = {"none": "have no footprint under layout.footprints", "no_library": "name a footprint with no library, where library:name is needed",
        "no_such_library": "name a library that isn't in any folder searched", "not_in_library": "name a footprint their library doesn't have"}


def _unresolved_message(problems: list[dict]) -> str:
    parts = []
    for why, text in _WHY.items():
        these = [x for x in problems if x["why"] == why]
        if these:
            listed = ", ".join(f"{x['ref']} ({x['footprint']})" if x["footprint"] else x["ref"] for x in these[:10])
            parts.append(f"{len(these)} {text}: {listed}{f' and {len(these) - 10} more' if len(these) > 10 else ''}")
    hint = "Give the folders holding their .pretty libraries with --footprints"
    if any(x["why"] == "no_library" for x in problems):
        hint += (". A board imported from EAGLE names its footprints with no library: export them into a .pretty folder and "
                 "prefix each name with it")
    return "footprints can't be found. " + "; ".join(parts) + ". " + hint


NS = uuid.UUID("6f2a6c1e-0b5e-4d0a-9f55-0d3b7d1f7a10")

RULES = {"min_clearance": 0.0, "min_connection": 0.0, "min_copper_edge_clearance": 0.5, "min_hole_clearance": 0.2032,
         "min_hole_to_hole": 0.2, "min_through_hole": 0.1524, "min_through_hole_diameter": 0.1524, "min_microvia_diameter": 0.2, "min_microvia_drill": 0.1, "min_track_width": 0.1524,
         "min_via_annular_width": 0.1778, "min_via_diameter": 0.6096, "min_silk_clearance": 0.127, "min_text_height": 0.8128,
         "min_text_thickness": 0.127, "max_error": 0.005}
# Conditions of a generated board rather than faults in it. Never suppress footprint or silkscreen checks to "ignore".
SEVERITIES = {"silk_overlap": "warning", "silk_over_copper": "warning", "silk_edge_clearance": "warning",
              "lib_footprint_issues": "warning", "lib_footprint_mismatch": "warning", "starved_thermal": "warning"}


class BuildError(ProjectError):
    """A build that stopped. `detail` holds what it stopped on as data, where there is any: an outline overflow's numbers, say."""

    def __init__(self, message: str, detail: dict | None = None):
        super().__init__(message)
        self.detail = detail or {}


# What KiCad's Python prints on its own account when pcbnew loads outside an app. It is never why a build failed.
_KICAD_NOISE = re.compile(r"assert .* failed in .*: create wxApp before calling this|^\S+\.cpp\(\d+\): assert |swig/python detected a memory leak")


def _placement_failure(stdout: str, stderr: str) -> BuildError:
    """The placer's own reason, first, and its data. KiCad's wx asserts are dropped, and so are the JSON lines, which go in `detail`."""
    detail = {}
    for x in toolchain.json_lines(stdout):
        if isinstance(x, dict) and "error" in x:
            detail = x
    said = [x for x in (stdout + "\n" + stderr).splitlines() if x.strip() and not _KICAD_NOISE.search(x) and not x.startswith("{")]
    return BuildError("placement failed: " + ("\n".join(said).strip()[-600:] or "the placer stopped without saying why"), detail)


def _uid(*parts: str) -> str:
    return str(uuid.uuid5(NS, "/".join(parts)))


def _q(text) -> str:
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"') + '"'


def stackup_text(bench: dict) -> str:
    st = bench["stackup"]
    copper, gaps = st["copper_um"], st["dielectric_mm"]
    names = ["F.Cu", *[f"In{i}.Cu" for i in range(1, len(copper) - 1)], "B.Cu"]
    out = ['(layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))']
    for i, nm in enumerate(names):
        out.append(f'(layer "{nm}" (type "copper") (thickness {copper[i] / 1000:g}))')
        if i < len(gaps):
            kind = "core" if i == len(gaps) // 2 else "prepreg"
            out.append(f'(layer "dielectric {i + 1}" (type "{kind}") (thickness {gaps[i]:g}) (material "FR4") '
                       f'(epsilon_r {st["epsilon_r"]:g}) (loss_tangent {st.get("loss_tangent", 0.02):g}))')
    out.append('(layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.01))')
    return " ".join(out)


def _select_paper(bench: dict) -> str:
    """Choose a standard drawing sheet that frames the board + origin margin + 110x32 mm title block."""
    layout = bench.get("layout") or {}
    ox, oy = (float(v) for v in (layout.get("origin_mm") or [0.0, 0.0]))
    bw, bh = (float(v) for v in (bench.get("outline_mm") or [80.0, 60.0]))
    for name, pw, ph in (("A4", 297.0, 210.0), ("A3", 420.0, 297.0), ("A2", 594.0, 420.0), ("A1", 841.0, 594.0)):
        if ox + bw <= pw - 15.0 and oy + bh <= ph - 15.0:
            # Ensure board bottom-right clears the bottom-right title block ([pw-120, ph-42]..[pw-10, ph-10]) by >= 10 mm.
            if not (ox + bw > pw - 130.0 and oy + bh > ph - 52.0):
                return name
    return "A1"


def seed_board(bench: dict) -> str:
    """An empty board with the stackup. pcbnew can't write a stackup, so this one step is text."""
    st = bench["stackup"]
    n = len(st["copper_um"])
    ids = [(0, "F.Cu"), *[(2 * i + 2, f"In{i}.Cu") for i in range(1, n - 1)], (2, "B.Cu")]
    copper = " ".join(f'({i} "{nm}" {"power" if nm.startswith("In") else "signal"})' for i, nm in ids)
    thick = sum(st["copper_um"]) / 1000 + sum(st["dielectric_mm"]) + 0.02
    paper = _select_paper(bench)
    return (f'(kicad_pcb (version 20260206) (generator "edaloop") (generator_version "10.0") '
            f'(general (thickness {thick:g}) (legacy_teardrops no)) (paper "{paper}") (layers {copper} '
            '(9 "F.Adhes" user "F.Adhesive") (11 "B.Adhes" user "B.Adhesive") (13 "F.Paste" user) (15 "B.Paste" user) '
            '(5 "F.SilkS" user "F.Silkscreen") (7 "B.SilkS" user "B.Silkscreen") (1 "F.Mask" user) (3 "B.Mask" user) '
            '(17 "Dwgs.User" user "User.Drawings") (19 "Cmts.User" user "User.Comments") (21 "Eco1.User" user "User.Eco1") '
            '(23 "Eco2.User" user "User.Eco2") (25 "Edge.Cuts" user) (27 "Margin" user) (31 "F.CrtYd" user "F.Courtyard") '
            '(29 "B.CrtYd" user "B.Courtyard") (35 "F.Fab" user) (33 "B.Fab" user)) '
            f'(setup (stackup {stackup_text(bench)} (copper_finish "ENIG") (dielectric_constraints no)) '
            '(pad_to_mask_clearance 0) (allow_soldermask_bridges_in_footprints no)) (net 0 "") (embedded_fonts no))\n')


DEFAULT_CLEARANCE_MM = 0.2   # copper to copper, every net class, unless the description's layout.clearance_mm says otherwise


def clearance_problems(bench: dict) -> list[str]:
    """What's wrong with `layout.clearance_mm`, the copper-to-copper rule the project is drawn to."""
    value = (bench.get("layout") or {}).get("clearance_mm")
    if value is None:
        return []
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 5:
        return [f"layout.clearance_mm must be a number of mm above 0, not {value!r}"]
    return []


def project_file(bench: dict, name: str) -> dict:
    from . import power as power_mod
    chains = bench["chain"]
    extra = [c[0] for c in bench.get("extra_chains") or []]
    rf_nets = [c[0] for c in chains] + extra
    proj_cfg = bench.get("project") or {}
    hdi_cfg = proj_cfg.get("hdi") or {}
    hsi_pairs = bench.get("hsi_pairs") or proj_cfg.get("hsi_pairs") or []
    rails = proj_cfg.get("rails") or []
    clearance = float((bench.get("layout") or {}).get("clearance_mm", hdi_cfg.get("clearance_mm", DEFAULT_CLEARANCE_MM)))
    rules = dict(RULES)
    if hdi_cfg:
        if hdi_cfg.get("min_track_width_mm") is not None:
            rules["min_track_width"] = float(hdi_cfg["min_track_width_mm"])
        if hdi_cfg.get("min_via_diameter_mm") is not None:
            rules["min_via_diameter"] = float(hdi_cfg["min_via_diameter_mm"])
        if hdi_cfg.get("min_via_drill_mm") is not None:
            rules["min_via_drill"] = float(hdi_cfg["min_via_drill_mm"])
        if hdi_cfg.get("min_via_annular_mm") is not None:
            rules["min_via_annular_width"] = float(hdi_cfg["min_via_annular_mm"])
        elif hdi_cfg.get("min_via_diameter_mm") is not None and hdi_cfg.get("min_via_drill_mm") is not None:
            rules["min_via_annular_width"] = max(0.05, round((float(hdi_cfg["min_via_diameter_mm"]) - float(hdi_cfg["min_via_drill_mm"])) / 2.0, 4))
        if hdi_cfg.get("min_hole_clearance_mm") is not None:
            rules["min_hole_clearance"] = float(hdi_cfg["min_hole_clearance_mm"])
    default = {"name": "Default", "clearance": clearance, "track_width": 0.2, "via_diameter": 0.61, "via_drill": 0.254,
               "microvia_diameter": 0.3, "microvia_drill": 0.1, "diff_pair_gap": 0.25, "diff_pair_via_gap": 0.25,
               "diff_pair_width": 0.2, "line_style": 0, "wire_width": 6, "bus_width": 12, "priority": 2147483647,
               "pcb_color": "rgba(0, 0, 0, 0.000)", "schematic_color": "rgba(0, 0, 0, 0.000)"}
    rf = {**default, "name": "RF", "track_width": bench["rf_line_width_mm"], "priority": 0}
    classes = [default, rf]
    patterns = [{"netclass": "RF", "pattern": n} for n in rf_nets]
    if hsi_pairs or hdi_cfg:
        hsi_clr = float(hdi_cfg.get("clearance_mm", min(clearance, 0.12)))
        hsi_w = float(hdi_cfg.get("diff_pair_width_mm", 0.14))
        hsi_g = float(hdi_cfg.get("diff_pair_gap_mm", 0.14))
        classes.append({
            **default, "name": "HSI", "clearance": hsi_clr, "track_width": hsi_w,
            "diff_pair_width": hsi_w, "diff_pair_gap": hsi_g, "diff_pair_via_gap": hsi_g, "priority": 1,
        })
        for pair in hsi_pairs:
            for side in ("pos", "neg"):
                if pair.get(side):
                    patterns.append({"netclass": "HSI", "pattern": str(pair[side])})
    if rails:
        cu = (bench.get("stackup") or {}).get("copper_um") or [35.0]
        inner_cu = min(float(x) for x in cu)
        outer_only = len(cu) <= 2
        pwr_widths = [
            power_mod.recommended_rail_width_mm(
                sum(float(v) for v in (r.get("loads") or {}).values()),
                inner_cu, outer=outer_only,
                max_rise_c=float(r.get("max_rise_c", 10.0)),
                current_margin=float(r.get("current_margin", power_mod.DEFAULT_CURRENT_MARGIN)),
            )
            for r in rails if isinstance(r, dict)
        ]
        classes.append({**default, "name": "Power", "track_width": max(pwr_widths, default=0.4), "priority": 2})
        for r in rails:
            if isinstance(r, dict) and r.get("net"):
                patterns.append({"netclass": "Power", "pattern": str(r["net"])})
    return {"board": {"design_settings": {"rules": rules, "rule_severities": SEVERITIES,
                                          "defaults": {"zones": {"min_clearance": 0.3}}}},
            "meta": {"filename": f"{name}.kicad_pro", "version": 3},
            "net_settings": {"classes": classes, "meta": {"version": 5},
                             "netclass_patterns": patterns},
            "sheets": [[_uid(name, "root"), "Root"]], "pcbnew": {}, "schematic": {}, "libraries": {}}


def chains_file(bench: dict) -> str:
    from .scripts.kicad_pcb import dump_chains
    rows = [(net, tuple(entry.split(".", 1)), tuple(leave.split(".", 1)))
            for net, entry, leave in [*bench["chain"], *(bench.get("extra_chains") or [])]]
    return dump_chains(rows, bench["rf_line_width_mm"], bench["layout"].get("net_width") or {},
                       "Generated from the board description. Edit that, not this.")


def project_yaml(bench: dict, name: str, chains: str) -> dict:
    cfg = bench["project"]
    reference = "In1.Cu" if len(bench["stackup"]["copper_um"]) > 2 else "B.Cu"
    pack = Path(toolchain.paths()["rule_pack"]).expanduser()
    has_rules = (pack / "manufacture/summit_standard.yaml").exists()
    gate = ["project_files", "schematic_readability", "erc", "drc", *(["rules"] if has_rules else []), "rf_path", "rf_preserved", "rf_reference", "rf_layout",
            "impedance", "power", "thermal_field", "em_hops", "cascade", "spice", "em_crosscheck", "requirements"]
    low, high = bench["band_mhz"]
    cascade = {"freq_mhz": [], "stages": []}
    if bench.get("stages"):
        cascade = {"freq_mhz": [low, 1000, high], "stages": bench["stages"]}
    elif not bench.get("design_table"):
        gate.remove("cascade")      # no stage values to work from, and a described schematic won't have them yet
    else:
        table = bench["design_table"]
        f = table["freq_mhz"]
        cascade = {"freq_mhz": [f], "stages": [
            {"name": r["stage"], "gain_db": [[f, r["gain_db"]]], "nf_db": [[f, r["nf_db"]]], **({"oip3_dbm": [[f, r["oip3_dbm"]]]} if "oip3_dbm" in r else {})}
            for r in table["rows"] if r["stage"] != "input cable"]}
    cascade["line_loss_db_per_mm"] = cfg.get("line_loss_db_per_mm", 0.004)
    bench_cfg = bench["spice"]
    hsi_pairs = bench.get("hsi_pairs") or cfg.get("hsi_pairs")
    hsi_clocks = bench.get("hsi_clocks") or cfg.get("hsi_clocks")
    pwr_extra = cfg.get("power") if isinstance(cfg.get("power"), dict) else {}
    from . import pin_contracts as pc_mod
    has_contracts = bool(cfg.get("pin_contracts") or bench.get("pin_contracts") or any(
        pc_mod._match_contract(str((p or {}).get("mpn") or ""), str((p or {}).get("value") or ""))
        for p in (bench.get("parts") or {}).values()
    ))
    return {"name": name, "board": f"{name}.kicad_pcb", "schematic": f"{name}.kicad_sch",
            "schematic_readability": {"parts": {ref: {k: part[k] for k in ("value", "mpn") if part.get(k)}
                                                 for ref, part in bench["parts"].items() if not part.get("dnp")}},
            "rf": {"chains": chains, "max_over_pct": 5,
                   "impedance": {"target": 50, "tol": 10, "max_freq_ghz": high / 1000 * 1.05, "min_section_rl_db": 20,
                                 "eps_eff": cfg.get("eps_eff", 3.25)}},
            "em": {"signal_layer": "F.Cu", "ground_layer": reference, "gap_um": 300, "side_um": 3000, "length_um": 10000,
                   "width_um": int(bench["rf_line_width_mm"] * 1000), "fmin_ghz": 1, "fmax_ghz": 5, "at_ghz": 3,
                   "target_ohm": 50, "tol_pct": 10, "max_spread_pct": 2,
                   "fast": {"solver": "emerge", "quality": "Draft", "adaptive_mesh": 4},
                   # Two independent solvers that agree, backed by the 2D reference. openEMS was dropped by the project owner: it reads
                   # 6 to 8% high on these coplanar coupons however its grid is refined (docs/openems-coupon-bias.md). A board can add it back.
                   "solvers": [{"solver": "emerge", "quality": "Accurate"},
                               {"solver": "palace", "quality": "Standard"}],
                   **(cfg.get("em") or {})},
            "power": {"max_rise_c": 10, "current_margin": 1.5, **pwr_extra, "rails": cfg["rails"]},
            "thermal": {"dx_mm": 0.05, "thermal_dx_mm": 0.2, "sublayers": 3, "h_w_m2k": 10, "supply_v": bench.get("supply_v", 5.0), **(cfg.get("thermal") or {})},
            "route": {"keep_nets": ["GND"], "reference_layers": [reference],
                      **({"hsi_pairs": hsi_pairs} if hsi_pairs else {}),
                      **({"hsi_clocks": hsi_clocks} if hsi_clocks else {}),
                      # Supply and control run under whole ground, not across the RF layer, so a board with an inner layer to spare uses it.
                      **({"power_layers": ["F.Cu", "In2.Cu", "B.Cu"], "layer_costs": {"F.Cu": 6.0, "In2.Cu": 1.0, "B.Cu": 1.5}}
                         if len(bench["stackup"]["copper_um"]) > 2 else {"power_layers": ["F.Cu", "B.Cu"]})},
            "stages": {"place": ["placement", "rf_path"], "rf": ["rf_path", "rf_preserved", "rf_reference", "impedance", "em_fast"],
                       "power": ["power", "thermal_field", "drc"], "signal": ["drc", "rf_preserved"]},
            **({"rules": {"pack": str(pack), "profile": "manufacture/summit_standard.yaml"}} if has_rules else {}),
            "em_hops": {"band_ghz": [low / 1000, high / 1000], "nets": [c[0] for c in bench["chain"]],
                        "solver": {"solver": "emerge", "quality": "Accurate"}, "min_rl_db": 15, "warn_rl_db": 20,
                        **(cfg.get("em_hops") or {})},
            "cascade": cascade,
            "spice": {"models": bench_cfg["models"], "benches": [bench_cfg["bench"]]},
            "requirements": [{"id": "R1", "text": "No DRC violations", "metric": "drc.violations", "max": 0},
                             {"id": "R2", "text": "Board fully connected", "metric": "drc.unconnected", "max": 0},
                             {"id": "R3", "text": "No vias in the RF path", "metric": "rf_path.vias", "max": 0},
                             {"id": "R4", "text": "RF path within 5% of its floor", "metric": "rf_path.over_pct", "max": 5},
                             {"id": "R5", "text": "Line within 10% of 50 ohm by field solver", "metric": "em_crosscheck.zc_ohm",
                              "min": 45, "max": 55},
                             {"id": "R6", "text": "Field solvers agree to 2%", "metric": "em_crosscheck.spread_pct", "max": 2},
                             {"id": "R7", "text": "Each RF hop's copper returns at least 15 dB in band", "metric": "em_hops.worst_rl_db",
                              "min": 15}],
            # The RF layout rules' limits, which placement builds to and the rf_layout check measures. Only what the description sets.
            **({"rf_layout": dict(cfg["rf_layout"])} if cfg.get("rf_layout") else {}),
            **({"hdi": dict(cfg["hdi"])} if cfg.get("hdi") else {}),
            **({"pin_contracts": cfg.get("pin_contracts") or bench.get("pin_contracts")} if (cfg.get("pin_contracts") or bench.get("pin_contracts")) else {}),
            "gate": [*gate, *(["hdi"] if cfg.get("hdi") and "hdi" not in gate else []), *(["pin_contracts"] if has_contracts and "pin_contracts" not in gate else [])], "waivers": []}


def make(bench_path: Path, out: Path, footprint_dirs: list[Path], quick: bool = False,
         refine: bool = False, guidelines: Path | None = None) -> dict:
    """Description to reviewed layout: build, (optional edaroute refine), ground, route, finish, the checks, and a review folder.

    With `quick`, the three-solver EM check is left out, for iterating. The gate then still reports it as missing, so nothing can be released.
    """
    from . import checks, controller, ground, route_classes
    from .project import Project
    if Path(out).is_dir() and any(Path(out).iterdir()):
        return {"made": False, "stopped_at": "build", "refused": f"{out} isn't empty. Build into a new folder, so that no routed board is overwritten"}
    missing = toolchain.missing_for_make()
    if missing:
        # Say it before placing anything: a run that would stop at routing does nothing useful first.
        return {"made": False, "stopped_at": "preflight", "missing": missing,
                "hint": "edaloop build, ground and the KiCad checks still run without the routers. See Requirements in the README"}
    started = time.monotonic()

    def say(step: str) -> None:
        # Routing and the checks can take many minutes. Progress goes to stderr, so a --json result on stdout stays clean.
        print(f"  make: {step} ({time.monotonic() - started:.0f} s in)", file=sys.stderr, flush=True)
    with toolchain.ipc_session():
        say("build")
        try:
            built = build(bench_path, out, footprint_dirs)
        except BuildError as e:
            return {"made": False, "stopped_at": "build", "refused": str(e), **({"detail": e.detail} if e.detail else {})}
        p = Project(out)
        bench_doc = yaml.safe_load((p.root / "board_description.yaml").read_text()) if (p.root / "board_description.yaml").exists() else {}
        steps = {"build": {k: built[k] for k in ("parts", "span_mm", "outline_mm", "unlisted_pads", "stand_in_footprints")}}
        if refine:
            say("refine")
            try:
                from edaroute import refine as er_refine
            except ImportError as e:
                raise BuildError("`make --refine` requires edaroute to be importable (pip install -e /path/to/edaroute)") from e
            rf = p.section("rf")
            refined_pcb = out / ".refined.kicad_pcb"
            ref_kw = {"guidelines": guidelines} if guidelines else {}
            steps["refine"] = er_refine.refine(p.board, p.root / rf["chains"], refined_pcb, budget_s=120.0, **ref_kw)
            shutil.copy(refined_pcb, p.board)
            refined_pcb.unlink(missing_ok=True)
        say("ground")
        steps["ground"] = ground.pad_vias(p)
        say("route")
        rf, cfg = p.section("rf"), p.section("route")
        pwr = p.section("power")
        routed = route_classes.route(
            p.board, p.root / rf["chains"], pwr.get("rails", []), p.root / ".edaloop" / "route_classes",
            list(cfg.get("keep_nets") or ["GND"]), max_rise_c=float(pwr.get("max_rise_c", 10)),
            rf_target_ohm=float((rf.get("impedance") or {}).get("target", 50)),
            reference_layers=tuple(cfg.get("reference_layers") or ("In1.Cu",)),
            power_layers=tuple(cfg["power_layers"]) if cfg.get("power_layers") else None,
            layer_costs=cfg.get("layer_costs"),
            hsi_pairs=cfg.get("hsi_pairs") or bench_doc.get("hsi_pairs"),
            hsi_clocks=cfg.get("hsi_clocks") or bench_doc.get("hsi_clocks"),
            hsi_cfg=p.section("hdi"),
            current_margin=float(pwr.get("current_margin", 1.5)),
            place_rf_fence=True,
            bench=bench_doc,
            rf_layout=p.section("rf_layout"),
        )
        (out / "route.log").write_text(json.dumps(routed, indent=1))
        steps["route"] = {"final_drc": routed.get("final_drc"), "rf_width": routed["rf_width_loop"][-1], "stopped_at": routed.get("stopped_at")}
        if routed.get("stopped_at") and routed.get("steps"):
            # Why it stopped, from the class it stopped at, so that the caller doesn't have to open route.log.
            last = routed["steps"][-1]
            steps["route"]["stopped_because"] = {"class": last.get("class"), "drc": last.get("drc"), "unreached": last.get("unreached")}
        if routed.get("stopped_at"):
            return {"made": False, "stopped_at": "route", "steps": steps}
        loop = routed.get("rf_width_loop") or []
        final_w = loop[-1].get("width_mm") if loop else None
        if isinstance(final_w, (int, float)) and not isinstance(final_w, bool):
            new_um = int(round(float(final_w) * 1000))
            proj_cfg = yaml.safe_load((out / "edaloop.yaml").read_text())
            em_cfg = proj_cfg.setdefault("em", {})
            if em_cfg.get("width_um") != new_um:
                em_cfg["width_um"] = new_um
                (out / "edaloop.yaml").write_text(yaml.safe_dump(proj_cfg, sort_keys=False, width=120))
        say("finish")
        steps["finish"] = ground.finish(p)
        p = Project(out)
        if quick:
            from .pcbfile import Board as _Board
            steps["checks"] = controller.run_all(p, skip=("em_crosscheck", "em_hops"), progress=lambda check: say(f"check {check}"))
            if any(t.kind != "via" for t in _Board(p.board).tracks):
                say("check em_hops_fast")
                ev_fast = checks.run_check(p, "em_hops_fast")
                steps["checks"].append({"check": ev_fast.check, "status": ev_fast.status, "summary": ev_fast.summary, "seconds": ev_fast.seconds})
        else:
            steps["checks"] = controller.run_all(p, progress=lambda check: say(f"check {check}"))
        steps["review"] = checks.review_pack(p)
    return {"made": True, "ready_to_release": steps["review"]["ready_to_release"], "next_action": controller.next_action(p), "steps": steps}


def build(bench_path: Path, out: Path, footprint_dirs: list[Path]) -> dict:
    """Write a project into `out`, which must be empty or absent. Nothing outside it is touched."""
    bench = yaml.safe_load(Path(bench_path).read_text())
    name = bench["name"]
    needed = [f"project.rails: {x['net']} load at {k}" for x in bench["project"]["rails"] for k, v in x["loads"].items() if not isinstance(v, (int, float))]
    if needed:
        raise BuildError("the description still needs these currents, in amps: " + "; ".join(needed))
    out = Path(out)
    existed = out.exists()
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise BuildError(f"{out} isn't empty. Build into a new folder, so that no routed board is overwritten")
    try:
        return _write(bench, name, bench_path, out, footprint_dirs)
    except BaseException:
        # Everything in the folder is this build's, since it was empty. Left behind, it would only make the next build refuse.
        for x in out.iterdir():
            shutil.rmtree(x) if x.is_dir() and not x.is_symlink() else x.unlink()
        if not existed:
            out.rmdir()
        raise


def place_problems(bench: dict) -> list[str]:
    """What's wrong with `layout.place`, which moves named parts by [dx, dy] mm from where placement put them."""
    offsets = (bench.get("layout") or {}).get("place")
    if offsets is None:
        return []
    if not isinstance(offsets, dict):
        return ["layout.place must map part references to [dx, dy] in mm"]
    parts = bench.get("parts") or {}
    problems = []
    for ref, value in offsets.items():
        if ref not in parts:
            problems.append(f"layout.place names {ref}, which isn't a part")
        elif not (isinstance(value, (list, tuple)) and len(value) == 2 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value)):
            problems.append(f"layout.place.{ref} must be [dx, dy] in mm, not {value!r}")
    return problems


def _write(bench: dict, name: str, bench_path: Path, out: Path, footprint_dirs: list[Path]) -> dict:
    placing = place_problems(bench)
    if placing:
        raise BuildError("; ".join(placing), {"error": "layout_place", "problems": placing})
    clearing = clearance_problems(bench)
    if clearing:
        raise BuildError("; ".join(clearing), {"error": "layout_clearance", "problems": clearing})
    unresolved = unresolved_footprints(bench, footprint_dirs)
    if unresolved:
        # Before anything is placed: the placer would stop at the first of these, with a traceback or a bare name.
        raise BuildError(_unresolved_message(unresolved), {"error": "unresolved_footprints", "parts": unresolved})
    footprint_dirs = [*footprint_dirs, BUNDLED_FOOTPRINTS]
    libs = {f.split(":")[0] for f in bench["layout"]["footprints"].values()}
    table = []
    copied, libs_from = set(), {}
    for root in footprint_dirs:
        for lib in sorted(libs - copied):
            if (Path(root) / f"{lib}.pretty").is_dir():
                shutil.copytree(Path(root) / f"{lib}.pretty", out / f"{lib}.pretty")
                table.append(f'  (lib (name "{lib}")(type "KiCad")(uri "${{KIPRJMOD}}/{lib}.pretty")(options "")(descr ""))')
                copied.add(lib)
                libs_from[lib] = Path(root)
    standing_in = stand_ins(bench, libs_from)
    if standing_in:
        # Said where it can't be missed. The board is placed from these, and project_files holds a guessed package back from release.
        print("  build: no land pattern named " + ", ".join(sorted({x["footprint"].split(":")[0] for x in standing_in}))
              + " was found in --footprints, so edaloop's stand-ins were used for " + ", ".join(
                  f"{x['ref']} ({x['footprint']}{', a guessed package' if x['assumed'] else ''})" for x in standing_in)
              + ". Give the real library with --footprints before building a board to fabricate", file=sys.stderr, flush=True)
    # KiCad's own libraries are listed through its path variable, not copied. Without them the project names
    # footprints it can't find, and ERC reports every one, though the board was placed from them.
    fp_var = _kicad_footprint_var()
    for lib in sorted(libs - copied):
        table.append(f'  (lib (name "{lib}")(type "KiCad")(uri "${{{fp_var}}}/{lib}.pretty")(options "")(descr "KiCad standard library"))')
    (out / "fp-lib-table").write_text("(fp_lib_table\n  (version 7)\n" + "\n".join(table) + "\n)\n")
    sheets = drawing.project_sheets(bench, name)
    for filename, text in sheets["files"].items():
        (out / filename).write_text(text)
    (out / "edaloop.kicad_sym").write_text(sheets["library"])
    (out / "sym-lib-table").write_text('(sym_lib_table\n  (version 7)\n  (lib (name "edaloop")(type "KiCad")'
                                       '(uri "${KIPRJMOD}/edaloop.kicad_sym")(options "")(descr ""))\n)\n')
    shutil.copy(bench_path, out / "board_description.yaml")
    chains = f"chains_{name}.yaml"
    (out / chains).write_text(chains_file(bench))
    proj_cfg = project_yaml(bench, name, chains)
    (out / "edaloop.yaml").write_text(yaml.safe_dump(proj_cfg, sort_keys=False, width=120))
    dru_cfg = (bench.get("project") or {}).get("dru_rules") or (bench.get("layout") or {}).get("dru_rules")
    if dru_cfg:
        from . import dru as dru_mod
        ref_lyr = (proj_cfg.get("route", {}).get("reference_layers") or ["In1.Cu"])[0]
        (out / f"{name}.kicad_dru").write_text(dru_mod.generate_dru(dru_cfg, reference_layer=ref_lyr))
    seed = out / ".seed.kicad_pcb"
    seed.write_text(seed_board(bench))
    spec = out / ".build_spec.json"
    spec.write_text(json.dumps({
        "parts": bench["parts"], "chain": [*bench["chain"]], "extra_chains": [*(bench.get("extra_chains") or [])], "ports": bench.get("ports") or [], "nets": bench["nets"], "pins": drawing.pin_map(bench), "open_pins": bench.get("open_pins") or [], "layout": bench["layout"],
        "rf_line_width_mm": bench["rf_line_width_mm"], "net_width": bench["layout"].get("net_width") or {},
        "rf_layout": {**rf_rules.DEFAULTS, **((bench.get("project") or {}).get("rf_layout") or {})},
        "outline": bench.get("outline_mm"), "lib_dirs": [str(out), *[str(x) for x in footprint_dirs], *standard_libs()],
        "uuids": sheets["uuids"], "sheet_of": sheets["placed"], "root": _uid(name, "root"),
        "sheet": "Root"}))
    r = toolchain.kicad_op("build_board", seed, spec, out / f"{name}.kicad_pcb", timeout=600)
    netlist = out / ".schematic_netlist.xml"
    x = toolchain.run([toolchain.paths()["kicad_cli"], "sch", "export", "netlist", "--format", "kicadxml", "-o", netlist, out / f"{name}.kicad_sch"], timeout=120)
    if x.returncode != 0 or not netlist.exists():
        raise BuildError(f"the drawn schematic won't export a netlist: {x.stderr.strip()[-300:]}")
    problems = drawing.check_netlist(netlist, bench)
    netlist.unlink()
    if problems:
        raise BuildError("the drawn schematic doesn't match the description: " + "; ".join(problems[:8]))
    # Written last: saving a board that had no project beside it writes one full of KiCad's default rules.
    (out / f"{name}.kicad_pro").write_text(json.dumps({**project_file(bench, name), "sheets": sheets["sheets"]}, indent=2))
    seed.unlink(missing_ok=True)
    spec.unlink(missing_ok=True)
    lines = toolchain.json_lines(r.stdout)
    if r.returncode != 0 or not lines:
        raise _placement_failure(r.stdout, r.stderr)
    result = lines[-1]
    moved = result.get("taps_beside") or {}
    if moved:
        # The placer set these taps beside the line to fold a row that wouldn't fit otherwise. edaloop.yaml says so, so that the
        # rf_layout check measures them against what was built, and the build's caller hears it.
        project = yaml.safe_load((out / "edaloop.yaml").read_text())
        given = (project.get("rf_layout") or {}).get("tap_stub_mm")
        stubs = {**({} if given is None else (given if isinstance(given, dict) else {}))}
        if not isinstance(given, (int, float)):
            stubs.update(moved)
            project.setdefault("rf_layout", {})["tap_stub_mm"] = stubs
            (out / "edaloop.yaml").write_text(yaml.safe_dump(project, sort_keys=False, width=120))
        print(f"  build: the RF path only fits folded between its connector's ports with {len(moved)} tap(s) beside the line "
              f"({', '.join(sorted(moved))}), which measured worse than on it on gain_block_demo", file=sys.stderr)
    if result.get("packed"):
        print("  build: the parts off the RF rows were packed round them, as the shelf below them would have made a strip "
              + ("past the outline" if bench.get("outline_mm") else "far longer than wide"), file=sys.stderr)
    for fold in result.get("folds") or []:
        print(f"  build: RF row {fold['row'] + 1} is too long for the outline along one line, so it's folded, turning at "
              f"{', '.join(fold['turns'])}", file=sys.stderr)
    return {**result, "stand_in_footprints": standing_in}
