"""How edaloop does on boards that are known to work.

Each sample is a shipping product whose design files are public. A failure on one is therefore a finding about edaloop first: it either
misread the board, or its check is wrong for a design that demonstrably works. Results are `pass`, `gap` (edaloop disagrees with the known
board or can't handle it) or `info` (a reading with nothing known to hold it against).
"""
from __future__ import annotations

import collections
import json
import math
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

from . import boardgen, checks, toolchain
from . import describe as described
from .pcbfile import Board, parse_sexpr

CACHE = Path.home() / ".cache" / "edaloop" / "evaluation"
MANIFEST = Path(__file__).resolve().parents[2] / "evaluation" / "samples.yaml"
RAW = "https://raw.githubusercontent.com/{owner}/{repo}/{commit}/{file}"
COPPER_LAYERS = {1, 2, 15, 16}


def load_samples(path: Path = MANIFEST) -> dict:
    data = yaml.safe_load(path.read_text())
    for sample in data["samples"].values():
        sample["fritzing_commit"] = data.get("fritzing_commit")
    return data["samples"]


def fritzing_score(sample: dict, board: Path) -> list[dict]:
    """Adafruit's own Fritzing part for this board, drawn separately from its netlist, as a second opinion on what edaloop read."""
    from . import fritzing, ground
    if not sample.get("fritzing"):
        return []
    part = fritzing.read_part(fritzing.fetch_part(sample["fritzing_commit"], sample["fritzing"]))
    _, nets = described.read_board(board)
    agree = fritzing.pin_agreement(part, nets)
    rows = [_row("fritzing.pins", agree["found"] >= 0.8 * agree["pins"], f"{agree['found']} of {agree['pins']} pins in Adafruit's part are nets on the board. Not found: {agree['missing'][:8]}")]
    facts = ground._facts(board, board.parent)
    x1, y1, x2, y2 = facts["outline"]
    if part["size_mm"]:
        mine, theirs = sorted([x2 - x1, y2 - y1]), sorted(part["size_mm"])
        close = all(abs(a - b) <= 1.0 for a, b in zip(mine, theirs))
        # A part's drawing can run past the board, as with an overhanging connector, so only a part smaller than the board disagrees with it.
        rows.append(_row("fritzing.size", True if close else None if all(b >= a - 1.0 for a, b in zip(mine, theirs)) else False, f"board {mine[0]:.1f} x {mine[1]:.1f} mm, part {theirs[0]:.1f} x {theirs[1]:.1f} mm"))
    pads = fritzing.pad_agreement(list(part["pads"].values()), [[p["x"], p["y"]] for p in facts["pads"]])
    if pads["compared"]:
        rows.append(_row("fritzing.pads", pads["share"] >= 0.8, f"{pads['share']:.0%} of the part's {pads['compared']} located pads have a board pad within 0.5 mm"))
    return rows


def fetch(sample: dict) -> Path:
    """The board file at its pinned commit, kept in a cache. Only ever parsed as data."""
    folder = CACHE / sample["repo"] / sample["commit"] / _cache_key(sample)
    out = folder / f"board{Path(sample['file']).suffix}"
    _download(sample, sample["file"], out)
    if sample.get("project"):
        _download(sample, sample["project"], out.with_suffix(".kicad_pro"))
        # A project's custom rules sit beside it under the same name, and KiCad's DRC reads them. Without them the board is judged by
        # its net classes alone, which a custom rule may relax on purpose. Most projects have none, and that's recorded so it isn't asked again.
        rules = str(Path(sample["project"]).with_suffix(".kicad_dru"))
        _download(sample, rules, out.with_suffix(".kicad_dru"), optional=True)
    return out


def _cache_key(sample: dict) -> str:
    """One repository can hold several boards, and an Eagle sample is the only one in its own."""
    return "" if sample["file"].endswith(".brd") else Path(sample["file"]).stem


def _download(sample: dict, file: str, out: Path, optional: bool = False) -> None:
    """Fetch one file at the pinned commit. An optional file that the commit doesn't have leaves a marker saying so, and no file."""
    absent = out.with_name(out.name + ".absent")
    if out.exists() or (optional and absent.exists()):
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    url = RAW.format(owner=sample.get("owner", "adafruit"), repo=sample["repo"], commit=sample["commit"], file=urllib.parse.quote(file))
    try:
        with urllib.request.urlopen(url, timeout=120) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if optional and e.code == 404:
            absent.write_text(f"{file} isn't in {sample['repo']} at {sample['commit']}\n")
            return
        raise
    temporary = out.with_name(out.name + ".tmp")
    temporary.write_bytes(data)
    temporary.rename(out)


def read_kicad(path: Path) -> dict:
    """What a released KiCad file says itself, before any upgrade, to hold the upgraded copy against. Older files say `module` and `fp_text`."""
    tree = parse_sexpr(path.read_text(errors="replace"))
    tracks = sum(1 for x in tree if isinstance(x, list) and x and x[0] in ("segment", "arc"))
    vias = sum(1 for x in tree if isinstance(x, list) and x and x[0] == "via")
    layers = next((x for x in tree if isinstance(x, list) and x and x[0] == "layers"), [])
    # A board can rename its copper layers, as `C1F` or `T`, so go by the layer's type.
    copper = sum(1 for x in layers[1:] if isinstance(x, list) and len(x) > 2 and str(x[2]) in ("signal", "power", "mixed", "jumper"))
    names = {x[1]: x[2] for x in tree if isinstance(x, list) and x and x[0] == "net" and len(x) > 2}
    groups: dict[str, set[str]] = {}
    elements = set()

    def reference(part: list) -> str:
        ref = next((str(x[2]) for x in part if isinstance(x, list) and len(x) > 2 and x[0] == "fp_text" and x[1] == "reference"), None)
        return ref or next((str(x[2]) for x in part if isinstance(x, list) and len(x) > 2 and x[0] == "property" and x[1] == "Reference"), "?")
    footprints = [(reference(x), x) for x in tree if isinstance(x, list) and x and x[0] in ("module", "footprint")]
    # A reference more than one footprint carries, as a stitching via drawn as a footprint, isn't one part, and `describe.read_board`
    # leaves such footprints out. They're left out here too, so the two are held against each other alike, and counted in `shared`.
    count = collections.Counter(ref for ref, _ in footprints)
    shared = {ref: n for ref, n in count.items() if n > 1}
    for ref, part in footprints:
        elements.add(ref)
        if ref in shared:
            continue
        for pad in (x for x in part if isinstance(x, list) and x and x[0] == "pad"):
            net = next((x for x in pad if isinstance(x, list) and x and x[0] == "net"), None)
            if not net or len(net) < 2:
                continue
            name = str(net[2]) if len(net) > 2 else str(names.get(net[1], net[1]))
            if name and not name.startswith("unconnected-"):
                groups.setdefault(name, set()).add(f"{ref}.{pad[1]}")
    return {"groups": [frozenset(v) for v in groups.values() if len(v) >= 2], "tracks": tracks, "vias": vias, "copper_layers": copper, "rules": _kicad_rules(tree), "elements": elements,
            "shared": shared}


def _kicad_rules(tree: list) -> dict:
    """The rules an older file carries itself. Newer files keep theirs in a project file, and `kicad-cli pcb upgrade` drops these without writing one."""
    def number(node: list, key: str) -> float | None:
        found = next((x for x in node if isinstance(x, list) and len(x) > 1 and x[0] == key), None)
        return float(found[1]) if found else None
    setup = next((x for x in tree if isinstance(x, list) and x and x[0] == "setup"), [])
    classes = [x for x in tree if isinstance(x, list) and x and x[0] == "net_class"]
    clearances = [v for v in [number(setup, "trace_clearance"), *(number(c, "clearance") for c in classes)] if v]
    widths = [v for v in [number(setup, "trace_min"), *(number(c, "trace_width") for c in classes)] if v]
    return {"clearance": min(clearances) if clearances else None, "width": min(widths) if widths else None, "edge": number(setup, "edge_clearance")}


# Faults in text, silk or mask aren't copper faults, and nor is a courtyard that overlaps another or holds a stitching via. Castellated and edge-launch pads meet the edge on purpose, and Eagle's keepouts import as rule areas that pads legitimately sit in.
_SEVERITIES = dict(text_height="ignore", text_thickness="ignore", silk_edge_clearance="ignore", unresolved_variable="ignore", malformed_courtyard="ignore", courtyards_overlap="warning", pth_inside_courtyard="warning",
                   copper_edge_clearance="warning", solder_mask_bridge="warning", items_not_allowed="warning")
# A footprint's library attributes and a fiducial's padstack aren't copper faults either, and KiCad only started checking them after these files were drawn.
_KICAD_SEVERITIES = {**_SEVERITIES, "footprint_type_mismatch": "warning", "padstack": "warning", "drill_out_of_range": "warning", "starved_thermal": "warning"}


def _lenient_project(name: str, clearance: float, width: float, edge: float, severities: dict) -> dict:
    """A project that judges a released board by its own stated clearance, with KiCad's newer general limits out of the way."""
    project = boardgen.project_file({"chain": [], "rf_line_width_mm": width}, name)
    project["board"]["design_settings"]["rules"].update(min_track_width=min(width, 0.1), min_clearance=0.0, min_via_annular_width=0.05, min_via_diameter=0.2,
                                                         min_through_hole_diameter=0.1, min_hole_clearance=0.1, min_hole_to_hole=0.1, min_text_height=0.0, min_text_thickness=0.0,
                                                         min_copper_edge_clearance=edge)
    project["board"]["design_settings"]["rule_severities"].update(severities)
    for c in project["net_settings"]["classes"]:
        c.update(clearance=clearance, track_width=width)
    return project


def copy_kicad_board(sample: dict, source: Path, facts: dict, out: Path, name: str) -> Path:
    """A working copy of a released KiCad board, in today's file format. kicad-cli reads old files and rewrites them. The cache stays as fetched."""
    out.mkdir(parents=True, exist_ok=True)
    board = out / f"{name}.kicad_pcb"
    shutil.copy(source, board)
    for ext in (".kicad_pro", ".kicad_dru"):
        if source.with_suffix(ext).exists():
            shutil.copy(source.with_suffix(ext), board.with_suffix(ext))
    r = toolchain.run([toolchain.paths()["kicad_cli"], "pcb", "upgrade", "--force", board], timeout=600)
    if r.returncode != 0:
        raise RuntimeError(f"kicad-cli couldn't upgrade it: {(r.stdout + r.stderr).strip()[-300:]}")
    if "(stackup" not in board.read_text(errors="replace"):
        # Older files don't state a stackup. `assumed` in samples.yaml supplies one, and readings that lean on it are reported, not judged.
        board.write_text(repair(board.read_text(errors="replace"), stack_for(sample, facts["copper_layers"])[0]))
    # An outline whose ends miss each other by a rounding is closed on the copy, and import.outline says by how much.
    # A stub drawn over a longer edge is dropped first, as for an Eagle import, so that its loose end isn't taken for a gap.
    text, facts["outline_stubs"] = eagle_outline(board.read_text(errors="replace"))
    text, facts["outline_gaps"] = close_outline(text)
    if facts["outline_gaps"] or facts["outline_stubs"]:
        board.write_text(text)
    pro = board.with_suffix(".kicad_pro")
    if source.with_suffix(".kicad_pro").exists():
        project = json.loads(pro.read_text())
        project["board"]["design_settings"].setdefault("rule_severities", {}).update(_KICAD_SEVERITIES)
    else:
        # A shade under the file's own rule, as with an Eagle file: stored coordinates are rounded, so copper it passed can read a micron short.
        rules = facts["rules"]
        project = _lenient_project(name, (rules["clearance"] or 0.2) * 0.99, rules["width"] or 0.2, rules["edge"] or 0.0, _KICAD_SEVERITIES)
    pro.write_text(json.dumps(project, indent=2))
    return board


def read_eagle(path: Path) -> dict:
    """What the released file itself says, to hold the import against."""
    root = ET.parse(path).getroot()
    groups, tracks, vias, used = [], 0, 0, set()
    elements = {e.get("name") for e in root.iter("element")}
    for signal in root.iter("signal"):
        pins = {f"{c.get('element')}.{c.get('pad')}" for c in signal.findall("contactref")}
        if len(pins) >= 2:
            groups.append(frozenset(pins))
        for wire in signal.findall("wire"):
            if int(wire.get("layer", 0)) <= 16:
                tracks += 1
                used.add(int(wire.get("layer")))
        vias += len(signal.findall("via"))
    params = {p.get("name"): p.get("value") for p in root.iter("param")}
    # DRC errors the designer approved in Eagle. Each carries only a hash, with no name or reason and no way to match it to KiCad's findings, so it's reported and never waives anything.
    approved = sum(1 for _ in root.iter("approved"))
    return {"groups": groups, "tracks": tracks, "vias": vias, "copper_layers": len(used) or 2, "rules": params, "elements": elements, "approved": approved}


def to_mm(value: str | None, default: float) -> float:
    m = re.match(r"([\d.]+)\s*(mil|mm|inch|mic)?", value or "")
    if not m:
        return default
    return float(m[1]) * {"mil": 0.0254, "mm": 1.0, "inch": 25.4, "mic": 0.001, None: 1.0}[m[2]]


def repair(text: str, stackup: dict | None) -> str:
    """Make an Eagle import loadable: items on a layer KiCad couldn't name, copper layers nothing uses, and a stackup."""
    text = text.replace('"UNDEFINED"', '"Cmts.User"')
    used = set(re.findall(r'\(layers?\s+"(In\d+\.Cu)"', text)) | set(re.findall(r'"(In\d+\.Cu)"\s*\)', text))
    def keep(m):
        return m[0] if m[1] in used else ""
    text = re.sub(r'[ \t]*\(\d+\s+"(In\d+\.Cu)"\s+signal\)\s*\n', keep, text)
    if stackup and "(stackup" not in text:
        text = re.sub(r"\(setup\b", "(setup (stackup " + boardgen.stackup_text({"stackup": stackup}) + ' (copper_finish "ENIG") (dielectric_constraints no))', text, count=1)
    return text


def eagle_holes(text: str) -> tuple[str, int]:
    """An Eagle `<hole>` is a bare drill with no copper. KiCad's importer makes it an NPTH pad the drill's size, then widens every round drilled pad,
    holes included, to the drill plus twice `rlMinPadTop` (`adjustFootprintForDesignRules` in pcb_io_eagle.cpp). That ring is copper the board
    doesn't have, so DRC reads tracks Eagle passed beside the hole as touching it. Eagle pads are always plated, so every NPTH pad in an Eagle
    import is a hole, and each goes back to its drill. Only for Eagle imports: a native KiCad NPTH pad can carry a copper ring on purpose."""
    out, at, count = [], 0, 0
    for m in re.finditer(r'\(pad\s+"[^"]*"\s+np_thru_hole\s+circle\b', text):
        if m.start() < at:
            continue
        depth, end = 0, m.start()
        for end in range(m.start(), len(text)):
            depth += {"(": 1, ")": -1}.get(text[end], 0)
            if depth == 0:
                break
        block = text[m.start():end + 1]
        drill = re.search(r"\(drill\s+([\d.]+)\s*\)", block)
        if drill:
            shrunk = re.sub(r"\(size\s+[\d.]+\s+[\d.]+\)", f"(size {drill[1]} {drill[1]})", block, count=1)
            count += shrunk != block
            block = shrunk
        out += [text[at:m.start()], block]
        at = end + 1
    return "".join(out) + text[at:], count


def _block_end(text: str, start: int) -> int:
    """The index of the parenthesis that closes the s-expression opening at `start`."""
    depth = 0
    for end in range(start, len(text)):
        depth += {"(": 1, ")": -1}.get(text[end], 0)
        if depth == 0:
            return end
    return len(text) - 1


def _on_segment(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float], tol: float = 1e-4) -> bool:
    (px, py), (ax, ay), (bx, by) = p, a, b
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    if length2 == 0:
        return math.hypot(px - ax, py - ay) <= tol
    t = ((px - ax) * dx + (py - ay) * dy) / length2
    if t < -tol or t > 1 + tol:
        return False
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy)) <= tol


def eagle_outline(text: str) -> tuple[str, int]:
    """Eagle cuts the board along every wire on its Dimension layer, so a short wire drawn over a longer one changes nothing. KiCad wants the
    Edge.Cuts segments to meet end to end, and reads such a wire as an open outline (`invalid_outline`), and then won't refill any pour. A
    straight edge lying wholly on another straight edge is dropped, as the cut is the same without it. A released KiCad file can carry such a stub too, and its copy gets the same. Arcs stay."""
    found = []
    for m in re.finditer(r"\(gr_line\s+\(start\s+([-\d.]+)\s+([-\d.]+)\)\s+\(end\s+([-\d.]+)\s+([-\d.]+)\)", text):
        end = _block_end(text, m.start())
        if '(layer "Edge.Cuts")' in text[m.start():end + 1]:
            a, b = (float(m[1]), float(m[2])), (float(m[3]), float(m[4]))
            found.append((m.start(), end, a, b, math.dist(a, b)))
    drop = []
    for i, (s, e, a, b, length) in enumerate(found):
        # Of two identical edges, the first is kept.
        if any(j != i and _on_segment(a, c, d) and _on_segment(b, c, d) and (other > length or (other == length and j < i))
               for j, (_, _, c, d, other) in enumerate(found)):
            drop.append((s, e))
    out, at = [], 0
    for s, e in drop:
        line_start = text.rfind("\n", 0, s) + 1
        cut = line_start if not text[line_start:s].strip() else s
        out.append(text[at:cut])
        at = e + 1
        if text[at:at + 1] == "\n":
            at += 1
    return "".join(out) + text[at:], len(drop)


# The widest gap between two outline ends that a copy closes, in mm. An assumed limit: wide enough for an outline drawn on a 1 or 2 mil
# grid and rounded (LimeRFE's widest is 0.057 mm), and far under any slot a fabricator would cut on purpose.
OUTLINE_GAP_MM = 0.1
_POINT = r"\(({key})\s+([-\d.]+)\s+([-\d.]+)\)"


def close_outline(text: str, tol: float = OUTLINE_GAP_MM) -> tuple[str, list[float]]:
    """Close the gaps in a board's outline that are only rounding. A fabricator cuts along the outline's Gerber, where an end that stops
    50 um short of the next makes the same cut, but KiCad reads any gap as an open outline (`invalid_outline`) and then refills no pour,
    so every pour reads as open. Each end of an Edge.Cuts line or arc that meets no other end is paired with the nearest such end within
    `tol`, when each is the other's nearest, and a line's end moves onto it. An arc stays as drawn, so two arc ends aren't joined. Only
    the board's own outline, at the top of a file as kicad-cli writes it: a footprint's drawings aren't touched. Returns the text and
    the width of each gap closed, in mm, so the copy can say what it changed."""
    items = []
    for m in re.finditer(r"(?<=\n\t)\((gr_line|gr_arc)\b", text):
        end = _block_end(text, m.start())
        block = text[m.start():end + 1]
        if '(layer "Edge.Cuts")' not in block:
            continue
        points = {k: (float(x[2]), float(x[3])) for k in ("start", "end") for x in [re.search(_POINT.format(key=k), block)] if x}
        if len(points) == 2:
            items.append({"at": (m.start(), end), "kind": m[1], "points": points})
    ends = [(i, k, it["points"][k]) for i, it in enumerate(items) for k in ("start", "end")]
    loose = [e for e in ends if not any(o is not e and math.dist(e[2], o[2]) <= 1e-6 for o in ends)]

    def nearest(n: int) -> tuple[float, int | None]:
        return min(((math.dist(loose[n][2], o[2]), j) for j, o in enumerate(loose) if j != n), default=(math.inf, None))
    moves: dict[tuple[int, str], tuple[float, float]] = {}
    gaps = []
    for n, e in enumerate(loose):
        d, j = nearest(n)
        if j is None or j < n or d > tol or nearest(j)[1] != n:
            continue
        o = loose[j]
        mover, target = (e, o) if items[e[0]]["kind"] == "gr_line" else (o, e)
        if items[mover[0]]["kind"] != "gr_line":
            continue
        moves[(mover[0], mover[1])] = target[2]
        gaps.append(round(d, 4))
    out, at = [], 0
    for i, it in enumerate(items):
        s, e = it["at"]
        block = text[s:e + 1]
        for k in ("start", "end"):
            if (i, k) in moves:
                x, y = moves[(i, k)]
                block = re.sub(_POINT.format(key=k), f"({k} {x:.6f} {y:.6f})", block, count=1)
        out += [text[at:s], block]
        at = e + 1
    return "".join(out) + text[at:], gaps


def stack_for(sample: dict, copper_layers: int) -> tuple[dict, list[str]]:
    """The stackup, and which of its values aren't stated by the board's own documents."""
    known, assumed = sample.get("known") or {}, sample.get("assumed") or {}
    default = {"copper_um": [35, 35], "dielectric_mm": [1.5], "epsilon_r": 4.5} if copper_layers == 2 else \
              {"copper_um": [35, 17.5, 17.5, 35], "dielectric_mm": [0.2, 1.1, 0.2], "epsilon_r": 4.5}
    stack, guesses = {}, []
    for key in ("copper_um", "dielectric_mm", "epsilon_r"):
        if key in known:
            stack[key] = known[key]
        else:
            stack[key] = assumed.get(key, default[key])
            guesses.append(key)
    stack["loss_tangent"] = 0.02
    return stack, guesses


def import_board(sample: dict, brd: Path, eagle: dict, out: Path, name: str) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    raw = out / "imported_raw.kicad_pcb"
    # kicad-cli leaves an empty rules file beside what it imports, so it reads a copy and the cache stays as fetched.
    source = out / "released.brd"
    shutil.copy(brd, source)
    r = toolchain.run([toolchain.paths()["kicad_cli"], "pcb", "import", "--format", "eagle", "-o", raw, source], timeout=300)
    if r.returncode != 0 or not raw.exists():
        raise RuntimeError(f"kicad-cli couldn't import it: {(r.stdout + r.stderr).strip()[-300:]}")
    stack, _ = stack_for(sample, eagle["copper_layers"])
    board = out / f"{name}.kicad_pcb"
    text, _ = eagle_holes(raw.read_text())
    text, _ = eagle_outline(text)
    board.write_text(repair(text, stack))
    raw.unlink()
    (out / "imported_raw.kicad_prl").unlink(missing_ok=True)
    # The released file's own clearances, so that DRC judges the board by the rules it was made to.
    rules = eagle["rules"]
    # A shade under the file's own rule: its coordinates are rounded in mils, so copper it passed can read a micron short after import.
    clearance = min(to_mm(rules.get(k), 0.2) for k in ("mdWireWire", "mdWirePad", "mdWireVia", "mdPadPad", "mdPadVia", "mdSmdPad", "mdSmdVia", "mdSmdSmd")) * 0.99
    width = to_mm(rules.get("msWidth"), 0.2)
    project = _lenient_project(name, clearance, width, to_mm(rules.get("mdCopperDimension"), 0.25), _SEVERITIES)
    board.with_suffix(".kicad_pro").write_text(json.dumps(project, indent=2))
    return board


def import_score(board: Path, eagle: dict) -> list[dict]:
    b = Board(board)
    parts, nets = described.read_board(board)
    tracks = sum(1 for t in b.tracks if t.kind != "via")
    vias = sum(1 for t in b.tracks if t.kind == "via")
    # KiCad wants a number on every reference, so its import turns a part called VBAT into VBAT0. That's the same part.
    def released(member: str) -> str:
        ref, _, pad = member.rpartition(".")
        return f"{ref[:-1]}.{pad}" if ref not in eagle["elements"] and ref.endswith("0") and ref[:-1] in eagle["elements"] else member
    groups = [frozenset(released(m) for m in v) for k, v in nets.items() if not k.startswith("unconnected-") and len(v) >= 2]
    same = len(set(groups) & set(eagle["groups"]))
    out = [_row("import.copper", tracks == eagle["tracks"] and vias == eagle["vias"], f"{tracks} tracks and {vias} vias, the file has {eagle['tracks']} and {eagle['vias']}"),
           _row("import.nets", same == len(set(eagle["groups"])), f"{same} of {len(set(eagle['groups']))} nets join the same pads as the released file" +
                (f", leaving out on both sides the footprints that share a reference: {_shared(eagle['shared'])}" if eagle.get("shared") else ""))]
    gaps, stubs = eagle.get("outline_gaps") or [], eagle.get("outline_stubs") or 0
    if gaps or stubs:
        said = [f"dropped {stubs} outline edges lying wholly on another"] if stubs else []
        if gaps:
            said.append(f"closed {len(gaps)} gaps in the released outline, {min(gaps)} to {max(gaps)} mm wide, by moving a line's end onto the next. "
                        f"KiCad reads any gap as an open outline and won't refill a pour; a gap up to {OUTLINE_GAP_MM} mm is taken as rounding (assumed)")
        out.append(_row("import.outline", None, "; ".join(said)))
    return out


def _shared(shared: dict) -> str:
    return ", ".join(f"{r} x{n}" for r, n in sorted(shared.items(), key=lambda x: -x[1]))


def describe_score(sample: dict, board: Path, name: str) -> tuple[list[dict], dict | None]:
    known = sample.get("known") or {}
    want = known.get("rf_path")
    band = known.get("band_mhz", [1, 2])
    stated = "rf_path" in known      # null says the board has none. Left out, nothing has been verified to hold the result against.
    # The connector pairs the board's own documents say its RF paths run between, for a board with too many routes to search.
    pairs = [[str(a), str(b)] for a, b in known.get("chains_hint") or []] or None
    try:
        d = described.describe(board, name, band, pairs=pairs)
    except described.DescribeError as e:
        if not stated:
            return [_row("describe.rf_path", None, f"found no single path, and none is stated to compare with: {e}"[:300])], None
        if want is None:
            return [_row("describe.rf_path", True, f"no RF path, as expected ({e})")], None
        return [_row("describe.rf_path", False, f"found no path, expected {' > '.join(want)}: {e}")], None
    path = [d["chain"][0][1].split(".")[0], *[c[2].split(".")[0] for c in d["chain"]]]
    if not stated:
        notes = [a for a in d.get("assumed") or [] if a.startswith("chains:")]
        return [_row("describe.rf_path", None, f"found {_paths(d['chain'])}, with no stated path to compare" +
                     (f", given the pairs {pairs}" if pairs else "") + (f". {'; '.join(notes)}" if notes else ""))], d
    if want is None:
        return [_row("describe.rf_path", False, f"found an RF path on a board with none: {' > '.join(path)}")], d
    return [_row("describe.rf_path", path == want, f"found {' > '.join(path)}, expected {' > '.join(want)}")], d


def _paths(chain: list) -> str:
    """Each path in a description's chain, as REF > REF, the paths split where one doesn't start at the part the last one ended at."""
    paths: list[list[str]] = []
    for _net, a, b in chain:
        ra, rb = a.split(".")[0], b.split(".")[0]
        if not paths or paths[-1][-1] != ra:
            paths.append([ra])
        paths[-1].append(rb)
    return "; ".join(" > ".join(p) for p in paths)


def _row(name: str, ok: bool | None, text: str) -> dict:
    return {"item": name, "result": "info" if ok is None else "pass" if ok else "gap", "text": text}


def project_for(sample: dict, out: Path, name: str, chain: list | None, width: float) -> None:
    known = sample.get("known") or {}
    reference = "In1.Cu" if len(Board(out / f"{name}.kicad_pcb").copper_thickness_um()) > 2 else "B.Cu"
    gap = 300
    cfg = {"name": name, "board": f"{name}.kicad_pcb", "route": {"keep_nets": ["GND"], "reference_layers": [reference]},
           "power": {"max_rise_c": 10, "rails": known.get("rails") or []}, "drc": {"refill_zones": True}, "rules": {},
           "thermal": {"dx_mm": 0.05, "thermal_dx_mm": 0.2, "sublayers": 3, "h_w_m2k": 10}}
    if known.get("supply_v"):
        cfg["thermal"]["supply_v"] = known["supply_v"]
    if known.get("part_watts"):
        cfg["thermal"]["part_watts"] = known["part_watts"]
    if chain:
        (out / "chains.yaml").write_text(boardgen.chains_file({"chain": chain, "rf_line_width_mm": width, "layout": {}}))
        low, high = known["band_mhz"]
        cfg["em"] = {"signal_layer": "F.Cu", "ground_layer": reference, "gap_um": gap, "side_um": 3000}
        cfg["rf"] = {"chains": "chains.yaml", "max_over_pct": 100, "impedance": {"target": 50, "tol": 10, "max_freq_ghz": high / 1000 * 1.05, "min_section_rl_db": 20}}
        cfg["em_hops"] = {"band_ghz": [round(low * 0.95 / 1000, 3), round(high * 1.05 / 1000, 3)], "reference_layer": reference, "min_rl_db": 15, "warn_rl_db": 20}
    (out / "edaloop.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))


_PAD = re.compile(r"\bpad (\S+) \[([^\]]*)\] of (\S+)", re.IGNORECASE)
_NO_NET_COPPER = re.compile(r"\b(?!pad\b)\w+ \[<no net>\] of (\S+)", re.IGNORECASE)


def _pads(message: str) -> set[str]:
    """The pads a KiCad DRC item list names, as REF.PAD."""
    return {f"{m[3]}.{m[1]}" for m in _PAD.finditer(message)}


def _pads_in_footprint_copper(message: str) -> set[str]:
    """Pads on a net that a violation finds touching no-net copper drawn in the same footprint."""
    owners = set(_NO_NET_COPPER.findall(message))
    return {f"{m[3]}.{m[1]}" for m in _PAD.finditer(message) if m[2] != "<no net>" and m[3] in owners}


def drc_rows(ev, approved: int = 0) -> list[dict]:
    """Opens and rule errors on a board that works. Copper drawn inside an Eagle footprint arrives with no net, so it reads as touching what it was
    made to touch, and is counted apart. A finding names every item it involves, so a fault against such copper counts there whichever item is first."""
    rows = []
    m = ev.metrics or {}
    if not m:
        rows.append(_row("known.drc", False, f"the check itself failed: {ev.summary}"))
    else:
        # `by_type` counts errors too, so the warnings are counted from the findings.
        by = dict(collections.Counter(f["id"].removeprefix("drc:") for f in ev.findings if f.get("severity") != "error").most_common(4))
        # The note on blocked refills is about opens, read below, not a rule error.
        hard = [f for f in ev.findings if f.get("severity") == "error" and f.get("id") not in ("drc:unconnected", "drc:refill_blocked")]
        # Copper drawn inside an Eagle footprint arrives with no net, so it reads as touching what it was made to touch.
        no_net = [f for f in hard if "[<no net>]" in f["message"] or "<no net>" in f["message"]]
        # What the released project's designer excluded in KiCad, item by item. It has no name or reason, so the check keeps it as an
        # error, but on a board that works it's a fault the designer looked at, not one edaloop misread. It's counted apart and named.
        excluded = [f for f in hard if f not in no_net and f["message"].endswith(checks.PROJECT_EXCLUDED)]
        errs = len(hard) - len(no_net) - len(excluded)
        # That copper also keeps a zone off the pad it covers, as with a split exposed pad, so the pad reads as open. Only a pad KiCad itself
        # reports touching no-net copper of its own footprint is set apart, and it's named. Any other open counts.
        covered = {pad for f in no_net for pad in _pads_in_footprint_copper(f["message"])}
        opens = [f for f in ev.findings if f.get("id") == "drc:unconnected"]
        held = [f for f in opens if any(pad in covered for pad in _pads(f["message"]))]
        free = m["unconnected"] - len(held)
        if m.get("refill_blocked") and m["unconnected"]:
            # The pours couldn't be refilled, so an open here may be an empty pour. That's the outline's finding, in known.drc, and not one about the copper.
            rows.append(_row("known.opens", None, f"{m['unconnected']} open connections, unjudged: the outline isn't closed, so KiCad couldn't refill the pours"))
        else:
            rows.append(_row("known.opens", free == 0, f"{free} open connections on a board that works" +
                             (f", and {len(held)} more at pads under footprint copper the import leaves on no net: {sorted({p for f in held for p in _pads(f['message']) if p in covered})}" if held else "")))
        types = dict(collections.Counter(f["id"].removeprefix("drc:") for f in hard if f not in no_net and f not in excluded).most_common(4))
        note = f" The released file approves {approved} DRC errors in Eagle, with no name or reason, so they aren't matched or waived." if approved else ""
        if excluded:
            kinds = dict(collections.Counter(f["id"].removeprefix("drc:") for f in excluded))
            missed = m.get("exclusions_kicad_missed") or 0
            note += (f" {len(excluded)} more the released project excludes in KiCad, item by item, with no name or reason {kinds}" +
                     (f", {missed} of them matched by their items where KiCad's marker has moved" if missed else "") + ".")
        rows.append(_row("known.drc", errs == 0, f"{errs} rule errors against the file's own clearances {types}, and {len(no_net)} more from footprint copper the import leaves on no net.{note} Warnings: {by}"))
    return rows


def _drc_errors(ev) -> tuple[int, int]:
    """Rule errors, and those of them that involve copper on no net. The note on a blocked refill is about opens, not a rule error."""
    hard = [f for f in ev.findings if f.get("severity") == "error" and f.get("id") not in ("drc:unconnected", "drc:refill_blocked")]
    no_net = sum("<no net>" in f["message"] for f in hard)
    return len(hard) - no_net, no_net


def checks_score(sample: dict, out: Path, chain: list | None, approved: int = 0) -> list[dict]:
    from .project import Project
    p = Project(out)
    rows = []
    rows += drc_rows(checks.run_check(p, "drc"), approved)
    ev = checks.run_check(p, "rules")
    fab = [f["message"] for f in ev.findings if f.get("severity") == "error"]
    rows.append(_row("known.fabricator", None if ev.status == "error" else not fab, ev.summary if ev.status == "error" else ("; ".join(fab)[:200] or "within the fabricator limits")))
    if chain:
        ev = checks.run_check(p, "rf_path")
        rows.append(_row("rf.length", None if ev.status != "error" else False, f"{ev.metrics.get('routed_mm')} mm routed, {ev.metrics.get('vias')} vias, floor {ev.metrics.get('floor_mm')} mm" if ev.metrics else ev.summary))
        ev = checks.run_check(p, "impedance")
        rows.append(_row("rf.impedance", None if ev.status != "error" else False, (f"Z0 average {ev.metrics.get('z_avg_min')} to {ev.metrics.get('z_avg_max')} ohm on an assumed stackup" if ev.metrics.get("rows") else "too short for circuitRF. In 2D: " + ", ".join(f"{r['net']} {r['z0_ohm']} ohm" for r in ev.metrics.get("read_in_2d") or [])) if ev.metrics else ev.summary))
        ev = checks.run_check(p, "em_hops")
        hops = (ev.metrics or {}).get("hops") or {}
        skipped = {k: v["unsolved"][:160] for k, v in ((ev.metrics or {}).get("unsolved_why") or {}).items()}
        rows.append(_row("rf.hops", False if skipped or ev.status == "error" else None, (", ".join(f"{k}: {v['rl_db']} dB return loss, {v['il_max_db']} dB loss" + (f" on {v['signal_layer']} over an assumed {v['reference_layer']}" if v.get("reference_assumed") else "")
                       for k, v in hops.items()) + (f". Couldn't model: {skipped}" if skipped else "")) if hops or skipped else ev.summary))
    if p.section("power").get("rails"):
        ev = checks.run_check(p, "power")
        fatal = [f["message"][:140] for f in ev.findings if f["severity"] == "error"]
        rows.append(_row("power.drop", not fatal and ev.status != "error", (f"worst drop {ev.metrics.get('worst_drop_mv')} mV at the stated load. " + (f"False alarm on a board that works: {fatal[:2]}" if fatal else "")) if ev.metrics else ev.summary))
        ev = checks.run_check(p, "thermal_field")
        m = ev.metrics or {}
        # Silicon stops at about 150 C. A rise past 125 C says a board rated for continuous use couldn't run, so the model is what's wrong.
        rise = m.get("part_rise_c")
        rows.append(_row("power.heat", rise is not None and rise < 125, f"copper +{m.get('rise_c')} C, with parts +{rise} C from {m.get('part_watts_total')} W at {m.get('part_h_w_m2k')} W/m2K" if m else ev.summary))
    return rows


def regenerate(sample: dict, board: Path, d: dict | None, eagle: dict, out: Path, name: str) -> list[dict]:
    """Rebuild the board from its netlist alone and hold the result against the released layout."""
    from . import compare as comparing
    from .project import Project
    if not d or not d.get("chain"):
        # Not "the board has none": describe may have stopped short of finding one, and its row says which.
        return [_row("regen.layout", False, "the placer only handles RF rows, and no RF path was described to place. describe.rf_path says why")]
    from . import describe as described
    try:
        described.export_board_footprints(board, out)
    except described.DescribeError as e:
        return [_row("regen.layout", False, str(e))]
    stack, _ = stack_for(sample, eagle["copper_layers"])
    bench, power = regen_bench(sample, d, stack)
    spec = out / "description.yaml"
    spec.write_text(yaml.safe_dump(bench, sort_keys=False))
    made = boardgen.make(spec, out / "generated", [out], True)
    if not made.get("made"):
        route = made.get("steps", {}).get("route") or {}
        why = made.get("refused") or made.get("missing") or route.get("stopped_because") or route
        return power + [_row("regen.layout", False, f"stopped at {made.get('stopped_at')}: {str(why)[:400]}")]
    new = out / "generated" / f"{name}.kicad_pcb"
    c = comparing.compare(new, board, [row[0] for row in d["chain"]])
    a, b = c["first_board"], c["second_board"]
    return power + [regen_connects(Project(out / "generated").ledger.latest().get("drc"), c["same_connections"]),
            _row("regen.size", None, f"{a['size_mm']} mm, released {b['size_mm']} mm"),
            _row("regen.rf", None, f"RF {sum(a['rf_mm'].values()):.2f} mm with {a['rf_vias']} vias, released {sum(b['rf_mm'].values()):.2f} mm with {b['rf_vias']} vias"),
            _row("regen.copper", None, f"{a['copper_mm']} mm of copper and {a['vias']} vias, released {b['copper_mm']} mm and {b['vias']}")]


def regen_bench(sample: dict, d: dict, stack: dict) -> tuple[dict, list[dict]]:
    """The description a rebuild is made from, and a row saying what it was given for power.

    `describe` finds a board's rails but not their loads, which it marks REQUIRED, and a build refuses a rail with a load unstated. A
    load is a person's to give, so the rebuild takes the rails `known.rails` states, as the checks level does, and otherwise none. The
    row says so: with no rails, nothing about power is judged on the rebuild, and it never reads as a pass."""
    known = (sample.get("known") or {}).get("rails")
    found = (d.get("project") or {}).get("rails") or []
    bench = {**d, "stackup": stack, "project": {**(d.get("project") or {}), "rails": list(known or [])},
             "layout": {**d["layout"], "unlisted_pads": "open", "footprints": described.imported_names(d["layout"]["footprints"])}}
    if known:
        return bench, [_row("regen.power", None, f"rebuilt with the {len(known)} rail(s) samples.yaml states")]
    if not found:
        return bench, []
    unstated = [f"{x['net']} ({sum(1 for v in x['loads'].values() if v == described.NEEDED)} loads unstated)" for x in found]
    return bench, [_row("regen.power", None, f"rebuilt with no rails, so power isn't judged: describe found {', '.join(unstated)}, "
                                             "and samples.yaml states no loads for them")]


def regen_connects(ev, same: bool) -> dict:
    """Whether the rebuilt board is whole. Judged on the drc evidence of the finished board, after `finish` replaces the by-class route and
    adds the stitching, not on the router's own count from before. Copper on no net comes from the released footprints and is counted apart."""
    if ev is None or not ev.metrics:
        return _row("regen.connects", False, f"the finished board's DRC didn't run: {ev.summary if ev else 'no drc evidence'}")
    errs, no_net = _drc_errors(ev)
    opens = ev.metrics["unconnected"]
    return _row("regen.connects", opens == 0 and errs == 0 and same,
                f"{opens} opens, {errs} errors and {no_net} more from footprint copper on no net, and {'the same' if same else 'different'} connections as the released board")


def evaluate_one(key: str, sample: dict, work: Path, level: str) -> dict:
    name = re.sub(r"\W", "_", key)
    out = work / key
    if out.exists():
        shutil.rmtree(out)
    result = {"sample": key, "title": sample["title"], "class": sample["class"], "product": sample["product"], "rows": []}
    try:
        source = fetch(sample)
        eagle = read_kicad(source) if source.suffix == ".kicad_pcb" else read_eagle(source)
        result["layers"] = eagle["copper_layers"]
        board = copy_kicad_board(sample, source, eagle, out, name) if source.suffix == ".kicad_pcb" else import_board(sample, source, eagle, out, name)
        result["rows"] += import_score(board, eagle)
        rows, d = describe_score(sample, board, name)
        result["rows"] += rows
        if d:
            # Kept, so the description a row was judged on can be read and rebuilt without describing the board again.
            (out / "description.yaml").write_text(yaml.safe_dump(d, sort_keys=False, width=120))
        result["rows"] += fritzing_score(sample, board)
        if level == "checks":
            known = sample.get("known") or {}
            chain = d["chain"] if d and (known.get("rf_path") or known.get("try_rf")) else None
            project_for(sample, out, name, chain, d["rf_line_width_mm"] if d else 0.2)
            result["rows"] += checks_score(sample, out, chain, eagle.get("approved", 0))
        if level == "regenerate":
            result["rows"] += regenerate(sample, board, d, eagle, out, name)
    except Exception as e:  # noqa: BLE001 - a sample that breaks edaloop is exactly what this is for, and mustn't stop the others
        result["rows"].append(_row("crash", False, f"{type(e).__name__}: {e}"[:400]))
    return result


def scorecard(results: list[dict]) -> dict:
    tally = {"pass": 0, "gap": 0, "info": 0}
    for r in results:
        for row in r["rows"]:
            tally[row["result"]] += 1
    return {"tally": tally, "samples": results}


def run(names: list[str], work: Path, level: str = "describe") -> dict:
    samples = load_samples()
    wanted = names or list(samples)
    unknown = [n for n in wanted if n not in samples]
    if unknown:
        raise ValueError(f"no such sample: {unknown}. There are {list(samples)}")
    work.mkdir(parents=True, exist_ok=True)
    results = []
    for i, n in enumerate(wanted, 1):
        print(f"[{i}/{len(wanted)}] {n}: {level} level", file=sys.stderr, flush=True)
        results.append(evaluate_one(n, samples[n], work, level))
    card = scorecard(results)
    (work / "scorecard.json").write_text(json.dumps(card, indent=1, default=str))
    return card
